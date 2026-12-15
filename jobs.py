from datetime import datetime, timezone
from uuid import UUID

from procrastinate import App, PsycopgConnector, RetryStrategy

import settings


queue = App(connector=PsycopgConnector(conninfo=settings.DATABASE_URL or ""))


@queue.task(name="breakthings.generate", retry=RetryStrategy(max_attempts=2, exponential_wait=3))
async def generate_step(step_id: str) -> None:
    from worker import process_step

    await process_step(UUID(step_id))


async def defer_step(connection, step_id: UUID) -> None:
    await generate_step.configure(connection=connection, lock=str(step_id)).defer_async(step_id=str(step_id))


@queue.periodic(cron="* * * * *")
@queue.task(name="breakthings.recover")
async def recover_interrupted_jobs(timestamp: int) -> None:
    manager = queue.job_manager
    for job in await manager.get_stalled_jobs(task_name="breakthings.generate"):
        await manager.retry_job_by_id_async(job.id, datetime.now(timezone.utc))
