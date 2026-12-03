from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_requests import read_payload, require_csrf
from app.api.login import require_access_session
from app.application.auth.consent import HealthDataAuthorizationRequired
from app.application.auth.session_activity import SessionExpired
from app.application.glucose.measurements import (
    DuplicateMeasurement, MeasurementTimeInvalid, record_measurement,
)
from app.database.session import get_db
from app.infrastructure.security.access_tokens import AccessClaims
from app.schemas.glucose import GlucoseMeasurementInput, GlucoseMeasurementResponse


router = APIRouter(prefix="/api/v1/glucose", tags=["glucose"])


@router.post(
    "/measurements", status_code=201, response_model=GlucoseMeasurementResponse,
    dependencies=[Depends(require_csrf)],
)
async def create_measurement(
    request: Request, response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseMeasurementResponse:
    data = await read_payload(request, GlucoseMeasurementInput)
    try:
        result = await record_measurement(
            session, claims, data, required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    except HealthDataAuthorizationRequired:
        raise HTTPException(403, "Health data authorization required") from None
    except SessionExpired:
        raise HTTPException(401, "Invalid or expired session") from None
    except MeasurementTimeInvalid:
        raise HTTPException(400, "Measurement time is outside the allowed recording window") from None
    except DuplicateMeasurement:
        raise HTTPException(409, "Possible duplicate; confirm before recording") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Could not record measurement") from None

    response.headers["Cache-Control"] = "no-store"
    return result
