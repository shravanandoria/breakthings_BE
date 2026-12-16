import argparse
import asyncio
import logging
from time import monotonic
from uuid import UUID, uuid4

import psycopg
from openai import APIError, APIStatusError, AsyncOpenAI, ContentFilterFinishReasonError, LengthFinishReasonError
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

import settings
from db import configure_connection, open_pool
from jobs import queue
from learning import evidence_for, queue_next_lesson, record
from learning_ai import GenerationUnavailable, make_intake, make_lesson, make_outline
from udemy import CourseSourceUnavailable, extract_public_outline


logger = logging.getLogger(__name__)
MAX_RUNS = 3


async def load_generation(connection, step_id: UUID) -> tuple[dict | None, dict | None]:
    pointer = await record(connection, "SELECT course_id FROM generation_steps WHERE id = %s", (step_id,))
    if not pointer:
        return None, None
    course = await record(connection, "SELECT * FROM courses WHERE id = %s FOR UPDATE", (pointer["course_id"],))
    step = await record(connection, "SELECT * FROM generation_steps WHERE id = %s FOR UPDATE", (step_id,))
    if not course or not step or course["revision"] != step["revision"] or step["state"] not in {"queued", "running"}:
        return None, None
    return course, step


async def import_udemy_outline(source: dict) -> dict:
    if not settings.OPENAI_API_KEY:
        return source
    try:
        async with AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=60, max_retries=0) as client:
            imported = await extract_public_outline(client, source["url"], settings.OPENAI_MODEL)
    except (CourseSourceUnavailable, APIError, ContentFilterFinishReasonError, LengthFinishReasonError, ValidationError):
        return {**source, "import_status": "unavailable"}
    return {**source, "import_status": "ready", "outline": imported.outline.model_dump()}


async def build_result(course: dict, step: dict, evidence: list[dict]):
    if step["kind"] == "intake":
        source = course["source"]
        if source["type"] == "udemy" and not source.get("import_status"):
            course["source"] = await import_udemy_outline(source)
        request = course["request"]
        if not any((request.get("goal"), request.get("notes"), course["clarification_history"],
                    course["source"].get("outline"))):
            return {"clarification": "What would you like to be able to do after this course?"}
        return await make_intake(course)
    if step["kind"] == "plan":
        return await make_outline(course, evidence)
    return await make_lesson(course, step["arguments"], evidence)


async def publish(connection, course: dict, step: dict, result) -> None:
    await connection.execute(
        "UPDATE generation_steps SET state = 'ready', retryable = false, error = NULL, updated_at = now() WHERE id = %s",
        (step["id"],),
    )
    if step["kind"] == "intake":
        if result.get("clarification"):
            await connection.execute(
                "UPDATE courses SET stage = 'clarification', clarification = %s, source = %s WHERE id = %s",
                (result["clarification"], Jsonb(course["source"]), course["id"]),
            )
        else:
            await connection.execute(
                """UPDATE courses SET title = %s, goal = %s, clarification = NULL, source = %s,
                   skills = %s WHERE id = %s""",
                (result["title"], result["goal"], Jsonb(course["source"]), Jsonb(result["skills"]), course["id"]),
            )
            course["outline"] = result["outline"]
            await queue_next_lesson(connection, course)
    elif step["kind"] == "plan":
        course["outline"] = result
        await queue_next_lesson(connection, course)
    else:
        lesson_id = uuid4()
        arguments = step["arguments"]
        await connection.execute(
            """INSERT INTO lessons (id, course_id, generation_id, module_index, objective_index, variant, body)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (lesson_id, course["id"], step["id"], arguments["module_index"], arguments["objective_index"],
             arguments["variant"], Jsonb(result)),
        )
        await connection.execute("UPDATE courses SET current_lesson_id = %s WHERE id = %s", (lesson_id, course["id"]))


async def save_failure(connection, step: dict, error: GenerationUnavailable) -> bool:
    retry = error.automatic_retry and step["run_count"] < MAX_RUNS
    async with connection.transaction():
        await connection.execute(
            """UPDATE generation_steps SET state = %s, retryable = %s, error = %s, updated_at = now()
               WHERE id = %s AND run_count = %s AND state = 'running'""",
            ("queued" if retry else "failed", error.retryable, str(error), step["id"], step["run_count"]),
        )
    return retry


def generation_error(error: Exception) -> GenerationUnavailable:
    if isinstance(error, GenerationUnavailable):
        return error
    if isinstance(error, APIStatusError):
        if error.code in {"credit_balance_exhausted", "insufficient_quota"}:
            return GenerationUnavailable("OpenAI project credits are exhausted.", retryable=True, automatic_retry=False)
        if error.status_code in {401, 403}:
            return GenerationUnavailable(
                "OpenAI rejected the configured credentials or model.", retryable=True, automatic_retry=False,
            )
        retryable = error.status_code in {408, 409, 429} or error.status_code >= 500
        return GenerationUnavailable("OpenAI could not complete generation.", retryable=retryable)
    if isinstance(error, ContentFilterFinishReasonError):
        return GenerationUnavailable("The model could not provide content for this step.")
    return GenerationUnavailable("OpenAI could not complete generation.", retryable=True)


async def process_step(step_id: UUID) -> None:
    started = monotonic()
    async with await psycopg.AsyncConnection.connect(settings.DATABASE_URL or "", row_factory=dict_row) as connection:
        await configure_connection(connection)
        async with connection.transaction():
            course, step = await load_generation(connection, step_id)
            if not course or not step:
                return
            if step["run_count"] >= MAX_RUNS:
                await connection.execute(
                    """UPDATE generation_steps SET state = 'failed', retryable = true,
                       error = 'Generation was interrupted. Try again.', updated_at = now() WHERE id = %s""",
                    (step_id,),
                )
                return
            step["run_count"] += 1
            await connection.execute(
                "UPDATE generation_steps SET state = 'running', run_count = %s, updated_at = now() WHERE id = %s",
                (step["run_count"], step_id),
            )
            evidence = await evidence_for(connection, course["id"])

        try:
            result = await build_result(course, step, evidence)
        except (GenerationUnavailable, APIError, ContentFilterFinishReasonError, LengthFinishReasonError, ValidationError) as exc:
            error = generation_error(exc)
            logger.warning("generation failed step=%s kind=%s attempt=%s", step_id, step["kind"], step["run_count"])
            if await save_failure(connection, step, error):
                raise error from None
            return

        async with connection.transaction():
            current, current_step = await load_generation(connection, step_id)
            if not current or not current_step or current_step["run_count"] != step["run_count"]:
                return
            current["source"] = course["source"]
            await publish(connection, current, step, result)
        logger.info("generation finished step=%s kind=%s duration=%.2fs", step_id, step["kind"], monotonic() - started)


async def run(install_queue: bool) -> None:
    if not settings.DATABASE_URL:
        raise RuntimeError("Configure DATABASE_URL before starting the worker.")
    async with open_pool() as pool, queue.open_async(pool=pool):
        if install_queue:
            await queue.schema_manager.apply_schema_async()
        else:
            await queue.run_worker_async(concurrency=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-queue", action="store_true")
    logging.basicConfig(level=logging.INFO)
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(run(parser.parse_args().install_queue))
