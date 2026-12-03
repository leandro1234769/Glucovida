import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_requests import read_payload, request_context
from app.api.login import clear_auth_cookies
from app.application.auth.password_recovery import (
    InvalidRecoveryToken, confirm_password_recovery, request_password_recovery,
)
from app.database.session import get_db
from app.infrastructure.email.verification import SmtpVerificationSender, VerificationDeliveryError
from app.infrastructure.redis.registration_limits import RegistrationRateLimited
from app.infrastructure.security.csrf import CsrfRejected
from app.schemas.auth import NewPassword, VerificationResendInput


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])


class RecoveryAccepted(BaseModel):
    message: str = "Si la cuenta puede recuperar el acceso, recibiras las instrucciones por correo."


class RecoveryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    new_password: NewPassword


async def _deliver(sender: SmtpVerificationSender, email: str, token: SecretStr) -> None:
    try:
        await sender.send(email, token, password_recovery=True)
    except VerificationDeliveryError:
        logger.warning("Password recovery email delivery failed")


def _too_many_requests(error: RegistrationRateLimited) -> HTTPException:
    return HTTPException(
        429, "Too many requests", headers={"Retry-After": str(error.retry_after)}
    )


@router.post("/password-recovery", status_code=202, response_model=RecoveryAccepted)
async def start_recovery(
    request: Request, response: Response, background: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> RecoveryAccepted:
    data = await read_payload(request, VerificationResendInput)
    context = request_context(request)
    limits = request.app.state.login_limits
    response.headers["Cache-Control"] = "no-store"
    try:
        request.app.state.csrf.require_origin(context.origin)
        await limits.require_recovery_ip(context.client_ip)
        try:
            await limits.require_recovery_account(data.email)
        except RegistrationRateLimited:
            return RecoveryAccepted()
        token = await request_password_recovery(session, data.email)
    except CsrfRejected:
        raise HTTPException(403, "Invalid request origin") from None
    except RegistrationRateLimited as error:
        raise _too_many_requests(error) from None
    except RedisError:
        raise HTTPException(503, "Authentication temporarily unavailable") from None

    if token is not None:
        background.add_task(_deliver, request.app.state.profile_verification_sender, data.email, token)
    return RecoveryAccepted()


@router.post("/password-recovery/confirm", status_code=204, response_class=Response)
async def finish_recovery(
    request: Request, session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    data = await read_payload(request, RecoveryConfirmation)
    context = request_context(request)
    try:
        request.app.state.csrf.require(context.origin, context.csrf_cookie, context.csrf_header)
        await request.app.state.login_limits.require_recovery_confirmation(context.client_ip)
        await confirm_password_recovery(session, data.token, data.new_password)
    except CsrfRejected:
        raise HTTPException(403, "Invalid request origin or CSRF token") from None
    except RegistrationRateLimited as error:
        raise _too_many_requests(error) from None
    except RedisError:
        raise HTTPException(503, "Authentication temporarily unavailable") from None
    except InvalidRecoveryToken:
        raise HTTPException(401, "Invalid or expired recovery token") from None

    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    clear_auth_cookies(response)
    return response
