from contextlib import contextmanager
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_requests import read_payload, request_context
from app.api.login import clear_auth_cookies, require_access_session
from app.api.registration import VerificationConfirmation
from app.application.auth.email_change import (
    EmailUnavailable, InvalidEmailChange,
    confirm_email_change, request_email_change,
)
from app.application.auth.password_change import InvalidCurrentPassword, change_password
from app.application.auth.session_activity import SessionExpired
from app.database.session import get_db
from app.infrastructure.email.verification import VerificationDeliveryError
from app.infrastructure.redis.registration_limits import RegistrationRateLimited
from app.infrastructure.security.access_tokens import AccessClaims
from app.infrastructure.security.csrf import CsrfRejected
from app.models import User
from app.schemas.auth import GivenNames, LoginInput, PasswordChangeInput, Surnames


router = APIRouter(prefix="/api/v1", tags=["profile"])
_profile_fields = (User.id, User.names, User.surnames, User.email, User.updated_at)


class ProfileResponse(BaseModel):
    id: UUID
    names: str
    surnames: str
    email: str
    updated_at: datetime


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    names: GivenNames | None = None
    surnames: Surnames | None = None

    @model_validator(mode="after")
    def require_names(self):
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("Provide at least one non-null name field")
        return self


def _require_csrf(request: Request) -> None:
    context = request_context(request)
    try:
        request.app.state.csrf.require(context.origin, context.csrf_cookie, context.csrf_header)
    except CsrfRejected:
        raise HTTPException(403, "Invalid request origin or CSRF token") from None


@router.get("/me", response_model=ProfileResponse)
async def get_profile(
    response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProfileResponse:
    query = select(*_profile_fields).where(
        User.id == claims.user_id, User.account_status == "active",
        User.auth_version == claims.auth_version,
    )
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        raise HTTPException(401, "Invalid or expired session")
    response.headers["Cache-Control"] = "no-store"
    return ProfileResponse.model_validate(row)


@router.patch("/me", response_model=ProfileResponse, dependencies=[Depends(_require_csrf)])
async def update_profile(
    request: Request, response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProfileResponse:
    data = await read_payload(request, ProfileUpdate)
    async with session.begin():
        statement = (
            update(User).where(
                User.id == claims.user_id, User.account_status == "active",
                User.auth_version == claims.auth_version,
            )
            .values(**data.model_dump(exclude_unset=True), updated_at=func.clock_timestamp())
            .returning(*_profile_fields)
        )
        row = (await session.execute(statement)).mappings().one_or_none()
        if row is None:
            raise HTTPException(401, "Invalid or expired session")
    response.headers["Cache-Control"] = "no-store"
    return ProfileResponse.model_validate(row)


class EmailChangeInput(LoginInput):
    password: SecretStr = Field(validation_alias="current_password")


@contextmanager
def _email_change_errors():
    try:
        yield
    except InvalidCurrentPassword:
        raise HTTPException(403, "Invalid current password") from None
    except InvalidEmailChange:
        raise HTTPException(400, "Invalid or expired email change token") from None
    except EmailUnavailable:
        raise HTTPException(409, "Email cannot be used") from None
    except SessionExpired:
        raise HTTPException(401, "Invalid or expired session") from None
    except RegistrationRateLimited as error:
        raise HTTPException(429, "Too many requests", headers={"Retry-After": str(error.retry_after)}) from None
    except (RedisError, VerificationDeliveryError):
        raise HTTPException(503, "Email change temporarily unavailable") from None


@router.post("/me/email-change", status_code=202, dependencies=[Depends(_require_csrf)])
async def start_email_change(
    request: Request, claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    data = await read_payload(request, EmailChangeInput)
    with _email_change_errors():
        await request.app.state.profile_limits.require(request_context(request).client_ip, str(claims.user_id))
        token = await request_email_change(
            session, claims, data.email, data.password,
            verification_ttl=request.app.state.profile_verification_ttl,
        )
        await request.app.state.profile_verification_sender.send(data.email, token, email_change=True)
    return Response(status_code=202, headers={"Cache-Control": "no-store"})


@router.post("/me/email-change/confirm", status_code=204, dependencies=[Depends(_require_csrf)])
async def finish_email_change(
    request: Request, claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    data = await read_payload(request, VerificationConfirmation)
    with _email_change_errors():
        await request.app.state.profile_limits.require(request_context(request).client_ip, str(claims.user_id))
        await confirm_email_change(session, claims, data.token)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.patch("/me/password", status_code=204, dependencies=[Depends(_require_csrf)])
async def update_password(
    request: Request, claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    data = await read_payload(request, PasswordChangeInput)
    limits = request.app.state.login_limits
    try:
        await limits.require_password_requests(request_context(request).client_ip, claims.session_id)
        await change_password(session, claims, data, limits)
    except (SessionExpired, InvalidCurrentPassword):
        raise HTTPException(401, "Invalid session or current password") from None
    except RegistrationRateLimited as error:
        raise HTTPException(
            429, "Too many requests", headers={"Retry-After": str(error.retry_after)}
        ) from None
    except RedisError:
        raise HTTPException(503, "Authentication temporarily unavailable") from None

    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    clear_auth_cookies(response)
    return response
