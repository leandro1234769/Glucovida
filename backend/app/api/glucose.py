from contextlib import contextmanager
from typing import Annotated, TypeVar
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_requests import read_payload, require_csrf
from app.api.login import require_access_session
from app.application.auth.consent import HealthDataAuthorizationRequired
from app.application.auth.session_activity import SessionExpired
from app.application.glucose.measurements import (
    DuplicateMeasurement, MeasurementNotFound, MeasurementTimeInvalid, StaleMeasurement,
    delete_measurement, edit_measurement, get_evolution, get_measurement, get_statistics, list_measurements, record_measurement,
)
from app.database.session import get_db
from app.infrastructure.security.access_tokens import AccessClaims
from app.schemas.glucose import (
    GlucoseDisplayQuery, GlucoseEvolutionQuery, GlucoseEvolutionResponse, GlucoseHistoryQuery, GlucoseHistoryResponse, GlucoseMeasurementInput, GlucoseMeasurementResponse,
    GlucoseMeasurementDelete, GlucoseMeasurementUpdate, GlucoseStatisticsResponse,
)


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


@contextmanager
def _history_errors():
    try:
        yield
    except HealthDataAuthorizationRequired:
        raise HTTPException(403, "Health data authorization required") from None
    except SessionExpired:
        raise HTTPException(401, "Invalid or expired session") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Could not retrieve measurements") from None


QueryModel = TypeVar("QueryModel", bound=BaseModel)


def _read_query(request: Request, model: type[QueryModel]) -> QueryModel:
    try:
        pairs = request.query_params.multi_items()
        if len(pairs) != len(request.query_params):
            raise ValueError("Duplicate query parameters")
        return model.model_validate(dict(pairs))
    except (ValidationError, ValueError):
        raise HTTPException(400, "Invalid filters or date interval") from None


@router.get("/statistics", response_model=GlucoseStatisticsResponse)
async def read_statistics(
    request: Request, response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseStatisticsResponse:
    filters = _read_query(request, GlucoseDisplayQuery)
    with _history_errors():
        result = await get_statistics(
            session, claims, filters, required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    response.headers["Cache-Control"] = "no-store"
    return result



@router.get("/evolution", response_model=GlucoseEvolutionResponse)
async def read_evolution(
    request: Request, response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseEvolutionResponse:
    filters = _read_query(request, GlucoseEvolutionQuery)
    with _history_errors():
        result = await get_evolution(
            session, claims, filters, required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/measurements", response_model=GlucoseHistoryResponse)
async def get_history(
    request: Request, response: Response,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseHistoryResponse:
    filters = _read_query(request, GlucoseHistoryQuery)

    with _history_errors():
        result = await list_measurements(
            session, claims, filters, required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/measurements/{measurement_id}", response_model=GlucoseMeasurementResponse)
async def get_measurement_detail(
    request: Request, response: Response, measurement_id: UUID,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseMeasurementResponse:
    with _history_errors():
        measurement = await get_measurement(
            session, claims, measurement_id, required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    if measurement is None:
        raise HTTPException(404, "Measurement not found", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return measurement


@router.patch(
    "/measurements/{measurement_id}", response_model=GlucoseMeasurementResponse,
    dependencies=[Depends(require_csrf)],
)
async def patch_measurement(
    request: Request, response: Response, measurement_id: UUID,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GlucoseMeasurementResponse:
    data = await read_payload(request, GlucoseMeasurementUpdate)
    try:
        result = await edit_measurement(
            session, claims, measurement_id, data,
            required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    except HealthDataAuthorizationRequired:
        raise HTTPException(403, "Health data authorization required") from None
    except SessionExpired:
        raise HTTPException(401, "Invalid or expired session") from None
    except MeasurementNotFound:
        raise HTTPException(404, "Measurement not found", headers={"Cache-Control": "no-store"}) from None
    except StaleMeasurement:
        raise HTTPException(409, "Reload the measurement before editing") from None
    except (MeasurementTimeInvalid, ValidationError):
        raise HTTPException(400, "Invalid measurement value, unit or time") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Could not update measurement") from None

    response.headers["Cache-Control"] = "no-store"
    return result


@router.delete(
    "/measurements/{measurement_id}", status_code=204, response_class=Response,
    dependencies=[Depends(require_csrf)],
)
async def remove_measurement(
    request: Request, measurement_id: UUID,
    claims: Annotated[AccessClaims, Depends(require_access_session)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    confirmation = await read_payload(request, GlucoseMeasurementDelete)
    try:
        await delete_measurement(
            session, claims, measurement_id, confirmation,
            required_version=request.app.state.health_data_version,
            environment=request.app.state.health_data_environment,
        )
    except HealthDataAuthorizationRequired:
        raise HTTPException(403, "Health data authorization required") from None
    except SessionExpired:
        raise HTTPException(401, "Invalid or expired session") from None
    except MeasurementNotFound:
        raise HTTPException(404, "Measurement not found", headers={"Cache-Control": "no-store"}) from None
    except StaleMeasurement:
        raise HTTPException(409, "Reload the measurement before deleting") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Could not delete measurement") from None

    return Response(status_code=204, headers={"Cache-Control": "no-store"})
