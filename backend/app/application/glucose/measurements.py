from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.auth.consent import require_health_data_authorization
from app.application.auth.session_activity import lock_active_account
from app.infrastructure.security.access_tokens import AccessClaims
from app.legal.catalog import Environment
from app.models import AuditEvent, GlucoseMeasurement, GlucoseMeasurementEdit
from app.schemas.glucose import (
    GlucoseDisplayQuery, GlucoseEvolutionQuery, GlucoseEvolutionResponse, GlucoseHistoryQuery, GlucoseHistoryResponse, GlucoseMeasurementDelete, GlucoseMeasurementInput,
    GlucoseMeasurementFields, GlucoseMeasurementResponse, GlucoseMeasurementSummary,
    GlucoseMeasurementUpdate, GlucoseStatisticsResponse, GlucoseUnit,
)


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
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        now = await session.scalar(select(func.clock_timestamp()))
        if not now - timedelta(days=365) <= data.measured_at <= now:
            raise MeasurementTimeInvalid

        if not data.confirm_duplicate:
            existing_id = await session.scalar(
                select(GlucoseMeasurement.id).where(
                    GlucoseMeasurement.user_id == owner_id,
                    GlucoseMeasurement.deleted_at.is_(None),
                    GlucoseMeasurement.measured_at == data.measured_at,
                    GlucoseMeasurement.unit == data.unit,
                    GlucoseMeasurement.value == data.value,
                ).limit(1)
            )
            if existing_id is not None:
                raise DuplicateMeasurement

        measurement = GlucoseMeasurement(
            user_id=owner_id, value=data.value, unit=data.unit, measured_at=data.measured_at,
            context=data.context, notes=data.notes, created_at=now,
        )
        session.add(measurement)
        await session.flush()
        session.add(AuditEvent(
            user_id=owner_id, session_id=claims.session_id, occurred_at=now,
            event_type="glucose_measurement_created", outcome="success",
        ))
        result = GlucoseMeasurementResponse.model_validate(measurement)
    return result


async def _authorized_owner(
    session: AsyncSession, claims: AccessClaims, required_version: str, environment: Environment,
) -> UUID:
    user = await lock_active_account(session, claims)
    await require_health_data_authorization(
        session, user.id, required_version=required_version, environment=environment,
    )
    return user.id


async def list_measurements(
    session: AsyncSession, claims: AccessClaims, filters: GlucoseHistoryQuery, *,
    required_version: str, environment: Environment,
) -> GlucoseHistoryResponse:
    measurement = GlucoseMeasurement
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        statement = select(
            measurement.id, measurement.value, measurement.unit,
            measurement.measured_at, measurement.context,
        ).where(measurement.user_id == owner_id, measurement.deleted_at.is_(None))
        if filters.from_at is not None:
            statement = statement.where(measurement.measured_at >= filters.from_at)
        if filters.to_at is not None:
            statement = statement.where(measurement.measured_at <= filters.to_at)
        if filters.context is not None:
            statement = statement.where(measurement.context == filters.context)
        ordering = (
            (measurement.measured_at.asc(), measurement.id.asc()) if filters.order == "asc"
            else (measurement.measured_at.desc(), measurement.id.desc())
        )
        rows = (await session.execute(
            statement.order_by(*ordering).offset(filters.offset).limit(filters.limit + 1)
        )).mappings().all()
        return GlucoseHistoryResponse(
            items=[GlucoseMeasurementSummary.model_validate(row) for row in rows[:filters.limit]],
            next_offset=filters.offset + filters.limit if len(rows) > filters.limit else None,
        )


async def get_measurement(
    session: AsyncSession, claims: AccessClaims, measurement_id: UUID, *,
    required_version: str, environment: Environment,
) -> GlucoseMeasurementResponse | None:
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        measurement = await session.scalar(select(GlucoseMeasurement).where(
            GlucoseMeasurement.id == measurement_id,
            GlucoseMeasurement.user_id == owner_id,
            GlucoseMeasurement.deleted_at.is_(None),
        ))
        return GlucoseMeasurementResponse.model_validate(measurement) if measurement is not None else None


class MeasurementNotFound(Exception):
    """No measurement with this identifier belongs to the current account."""


class StaleMeasurement(Exception):
    """The client edited an older version of the measurement."""


def _audit_value(value: datetime | Decimal | str | None) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


async def edit_measurement(
    session: AsyncSession, claims: AccessClaims, measurement_id: UUID,
    edit: GlucoseMeasurementUpdate, *, required_version: str, environment: Environment,
) -> GlucoseMeasurementResponse:
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        measurement = await session.scalar(
            select(GlucoseMeasurement).where(
                GlucoseMeasurement.id == measurement_id,
                GlucoseMeasurement.user_id == owner_id,
                GlucoseMeasurement.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )
        if measurement is None:
            raise MeasurementNotFound
        if measurement.version != edit.expected_version:
            raise StaleMeasurement

        before = {name: getattr(measurement, name) for name in GlucoseMeasurementFields.model_fields}
        merged = {**before, **edit.model_dump(exclude={"expected_version"}, exclude_unset=True)}
        merged["measured_at"] = merged["measured_at"].isoformat()
        data = GlucoseMeasurementFields.model_validate(merged)
        if not measurement.created_at - timedelta(days=365) <= data.measured_at <= measurement.created_at:
            raise MeasurementTimeInvalid

        changed = {name: value for name, value in data.model_dump().items() if value != before[name]}
        if not changed:
            return GlucoseMeasurementResponse.model_validate(measurement)

        now = await session.scalar(select(func.clock_timestamp()))
        for name, value in changed.items():
            setattr(measurement, name, value)
        measurement.updated_at = now
        measurement.version += 1
        session.add(GlucoseMeasurementEdit(
            measurement_id=measurement.id, user_id=owner_id, occurred_at=now,
            changes={
                name: {"before": _audit_value(before[name]), "after": _audit_value(value)}
                for name, value in changed.items()
            },
        ))
        result = GlucoseMeasurementResponse.model_validate(measurement)
    return result


async def delete_measurement(
    session: AsyncSession, claims: AccessClaims, measurement_id: UUID,
    deletion: GlucoseMeasurementDelete, *, required_version: str, environment: Environment,
) -> None:
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        measurement = await session.scalar(
            select(GlucoseMeasurement).where(
                GlucoseMeasurement.id == measurement_id,
                GlucoseMeasurement.user_id == owner_id,
                GlucoseMeasurement.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )
        if measurement is None:
            raise MeasurementNotFound
        if measurement.version != deletion.expected_version:
            raise StaleMeasurement

        now = await session.scalar(select(func.clock_timestamp()))
        measurement.deleted_at = now
        measurement.purge_after = now + timedelta(days=30)
        session.add(AuditEvent(
            user_id=owner_id, session_id=claims.session_id, occurred_at=now,
            event_type="glucose_measurement_deleted", outcome="success",
            event_metadata={"measurement_id": str(measurement.id)},
        ))


_MG_DL_PER_MMOL_L = Decimal("18.0182")


async def get_statistics(
    session: AsyncSession, claims: AccessClaims, filters: GlucoseDisplayQuery, *,
    required_version: str, environment: Environment,
) -> GlucoseStatisticsResponse:
    measurement = GlucoseMeasurement
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        end = filters.to_at
        if end is None:
            end = await session.scalar(select(func.clock_timestamp()))
        start = filters.from_at if filters.from_at is not None else end - timedelta(days=30)

        value = _display_value(filters.unit)
        statement = select(
            func.count(),
            func.round(func.avg(value), 2),
            func.round(func.min(value), 2),
            func.round(func.max(value), 2),
        ).where(
            measurement.user_id == owner_id,
            measurement.deleted_at.is_(None),
            measurement.measured_at >= start,
            measurement.measured_at <= end,
            measurement.unit.in_(("mg/dL", "mmol/L")),
        )
        if filters.context is not None:
            statement = statement.where(measurement.context == filters.context)
        count, average, minimum, maximum = (await session.execute(statement)).one()

    return GlucoseStatisticsResponse(
        from_at=start, to_at=end, context=filters.context, unit=filters.unit,
        count=count, average=average, minimum=minimum, maximum=maximum,
    )


def _display_value(unit: GlucoseUnit):
    measurement = GlucoseMeasurement
    if unit == "mg/dL":
        converted = measurement.value * _MG_DL_PER_MMOL_L
    else:
        converted = measurement.value / _MG_DL_PER_MMOL_L
    return case((measurement.unit == unit, measurement.value), else_=converted)


async def get_evolution(
    session: AsyncSession, claims: AccessClaims, filters: GlucoseEvolutionQuery, *,
    required_version: str, environment: Environment,
) -> GlucoseEvolutionResponse:
    measurement = GlucoseMeasurement
    async with session.begin():
        owner_id = await _authorized_owner(session, claims, required_version, environment)
        end = filters.to_at
        if end is None:
            end = await session.scalar(select(func.clock_timestamp()))
        start = filters.from_at if filters.from_at is not None else end - timedelta(days=int(filters.days or "30"))

        statement = select(
            measurement.id, func.round(_display_value(filters.unit), 2).label("value"),
            measurement.measured_at, measurement.context,
        ).where(
            measurement.user_id == owner_id,
            measurement.deleted_at.is_(None),
            measurement.measured_at >= start,
            measurement.measured_at <= end,
            measurement.unit.in_(("mg/dL", "mmol/L")),
        )
        if filters.context is not None:
            statement = statement.where(measurement.context == filters.context)
        rows = (await session.execute(
            statement.order_by(measurement.measured_at, measurement.id)
            .offset(filters.offset).limit(filters.limit + 1)
        )).mappings().all()

    return GlucoseEvolutionResponse(
        from_at=start, to_at=end, context=filters.context, unit=filters.unit,
        points=[
            GlucoseMeasurementSummary.model_validate({**row, "unit": filters.unit})
            for row in rows[:filters.limit]
        ],
        next_offset=filters.offset + filters.limit if len(rows) > filters.limit else None,
    )
