import argparse
import asyncio
import os
import sys

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.session import create_database_engine
from app.models import AuditEvent, GlucoseMeasurement


async def purge_due_measurements(session: AsyncSession, *, batch_size: int = 100) -> int:
    if not 1 <= batch_size <= 1000:
        raise ValueError("Batch size must be between 1 and 1000")

    async with session.begin():
        due = (
            select(GlucoseMeasurement.id)
            .where(GlucoseMeasurement.purge_after <= func.statement_timestamp())
            .order_by(GlucoseMeasurement.purge_after, GlucoseMeasurement.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        purged = (await session.scalars(
            delete(GlucoseMeasurement)
            .where(GlucoseMeasurement.id.in_(due))
            .returning(GlucoseMeasurement.id)
        )).all()
        session.add_all([
            AuditEvent(
                event_type="glucose_measurement_purged", outcome="success",
                event_metadata={"measurement_id": str(measurement_id)},
            )
            for measurement_id in purged
        ])
    return len(purged)


async def _run(database_url: str, batch_size: int) -> int:
    engine = create_database_engine(database_url)
    try:
        sessions = async_sessionmaker(engine)
        async with sessions() as session:
            return await purge_due_measurements(session, batch_size=batch_size)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Purge a batch of expired measurement tombstones")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 1000:
        parser.error("--batch-size must be between 1 and 1000")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL is required")

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            count = runner.run(_run(database_url, args.batch_size))
    except SQLAlchemyError:
        raise SystemExit("Measurement purge failed; retry the batch") from None
    print(f"Purged measurements: {count}")


if __name__ == "__main__":
    main()
