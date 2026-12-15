from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import settings


async def configure_connection(connection) -> None:
    await connection.execute("SET search_path TO breakthings")
    await connection.commit()


@asynccontextmanager
async def open_pool():
    if not settings.DATABASE_URL:
        raise RuntimeError("Configure DATABASE_URL before starting database operations.")
    async with AsyncConnectionPool(
        settings.DATABASE_URL, min_size=1, max_size=5, open=False, kwargs={"row_factory": dict_row},
        configure=configure_connection,
    ) as pool:
        await pool.wait()
        yield pool
