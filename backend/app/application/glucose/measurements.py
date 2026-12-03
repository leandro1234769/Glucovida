from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.auth.consent import require_health_data_authorization
from app.application.auth.session_activity import lock_active_account
from app.infrastructure.security.access_tokens import AccessClaims
from app.legal.catalog import Environment
from app.models import AuditEvent, GlucoseMeasurement
from app.schemas.glucose import GlucoseMeasurementInput, GlucoseMeasurementResponse


class MeasurementTimeInvalid(Exception):
    """The measurement is outside the recording window."""


class DuplicateMeasurement(Exception):
    """A matching measurement exists for the same account."""


async def record_measurement(
    session: AsyncSession, claims: AccessClaims, data: GlucoseMeasurementInput, *,
    required_version: str, environment: Environment,
) -> GlucoseMeasurementResponse:
    async with session.begin():
        # Serialize creates and consent changes on the same account.
        user = await lock_active_account(session, claims)
        await require_health_data_authorization(
            session, user.id, required_version=required_version, environment=environment,
        )
        now = await session.scalar(select(func.clock_timestamp()))
        if not now - timedelta(days=365) <= data.measured_at <= now:
            raise MeasurementTimeInvalid

        if not data.confirm_duplicate:
            existing_id = await session.scalar(
                select(GlucoseMeasurement.id).where(
                    GlucoseMeasurement.user_id == user.id,
                    GlucoseMeasurement.measured_at == data.measured_at,
                    GlucoseMeasurement.unit == data.unit,
                    GlucoseMeasurement.value == data.value,
                ).limit(1)
            )
            if existing_id is not None:
                raise DuplicateMeasurement

        measurement = GlucoseMeasurement(
            user_id=user.id, value=data.value, unit=data.unit, measured_at=data.measured_at,
            context=data.context, notes=data.notes, created_at=now,
        )
        session.add(measurement)
        await session.flush()
        session.add(AuditEvent(
            user_id=user.id, session_id=claims.session_id, occurred_at=now,
            event_type="glucose_measurement_created", outcome="success",
        ))
        result = GlucoseMeasurementResponse.model_validate(measurement)
    return result
