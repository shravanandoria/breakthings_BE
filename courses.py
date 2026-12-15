from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from auth import CurrentUser
from jobs import defer_step
from learning import (
    course_detail,
    enqueue,
    existing_attempt,
    grade,
    overview,
    owned_course,
    public_lesson,
    queue_next_lesson,
    record,
    rows,
    save_attempt,
    save_position,
)
from sources import normalize_source


router = APIRouter(prefix="/v1/courses", tags=["Courses"])


def database(request: Request) -> AsyncConnectionPool:
    if request.app.state.pool is None:
        raise HTTPException(status_code=503, detail="The database is not configured.")
    return request.app.state.pool


Database = Annotated[AsyncConnectionPool, Depends(database)]


class CourseRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    goal: str | None = Field(default=None, min_length=1, max_length=3000)
    source_url: str | None = Field(default=None, min_length=1, max_length=2048)
    notes: str | None = Field(default=None, min_length=1, max_length=12_000)
    weekly_minutes: int | None = Field(default=None, ge=15, le=2400)
    experience: Literal["beginner", "some_experience", "experienced"] | None = None

    @model_validator(mode="after")
    def require_intake(self):
        if not any((self.goal, self.source_url, self.notes)):
            raise ValueError("Provide a learning goal or course link.")
        return self


class ClarificationRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    reply: str = Field(min_length=1, max_length=3000)


class AnswersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: dict[UUID, Annotated[int, Field(strict=True, ge=0, le=3)] | None] = Field(min_length=1, max_length=6)

    def normalized(self) -> dict[str, int | None]:
        return {str(question_id): choice for question_id, choice in self.answers.items()}


@router.post("", status_code=202)
async def create_course(
    body: CourseRequest, owner: CurrentUser, pool: Database,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128)] = None,
):
    try:
        source = normalize_source(body.source_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    intake = {**body.model_dump(), "source_url": source.get("url")}
    async with pool.connection() as connection:
        course = await record(
            connection,
            """INSERT INTO courses (id, owner_id, creation_key, request, source) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (owner_id, creation_key) DO NOTHING RETURNING *""",
            (uuid4(), owner, idempotency_key, Jsonb(intake), Jsonb(source)),
        )
        if course:
            await enqueue(connection, course, "intake")
        else:
            course = await record(connection, "SELECT * FROM courses WHERE owner_id = %s AND creation_key = %s",
                                  (owner, idempotency_key))
            if not course or course["request"] != intake:
                raise HTTPException(status_code=409, detail="This idempotency key was already used for another intake.")
        return {"id": course["id"], "stage": course["stage"]}


@router.get("")
async def list_courses(owner: CurrentUser, pool: Database, limit: Annotated[int, Field(ge=1, le=100)] = 50):
    async with pool.connection() as connection:
        matching = await rows(connection, "SELECT * FROM courses WHERE owner_id = %s ORDER BY created_at DESC LIMIT %s",
                              (owner, limit))
        return {"courses": [overview(course) for course in matching]}


@router.get("/{course_id}")
async def get_course(course_id: UUID, owner: CurrentUser, pool: Database):
    async with pool.connection() as connection:
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return await course_detail(connection, await owned_course(connection, course_id, owner))


@router.post("/{course_id}/clarification", status_code=202)
async def clarify_course(course_id: UUID, body: ClarificationRequest, owner: CurrentUser, pool: Database):
    async with pool.connection() as connection:
        course = await owned_course(connection, course_id, owner, for_update=True)
        if course["intake_reply"] == body.reply:
            return {"id": course_id, "stage": course["stage"]}
        if course["stage"] != "clarification":
            raise HTTPException(status_code=409, detail="The course is not waiting for clarification.")
        await connection.execute(
            "UPDATE courses SET intake_reply = %s, clarification = NULL, stage = 'intake' WHERE id = %s",
            (body.reply, course_id),
        )
        await enqueue(connection, course, "intake")
        return {"id": course_id, "stage": "intake"}


@router.post("/{course_id}/diagnostic", status_code=202)
async def submit_diagnostic(course_id: UUID, body: AnswersRequest, owner: CurrentUser, pool: Database):
    answers = body.normalized()
    async with pool.connection() as connection:
        course = await owned_course(connection, course_id, owner, for_update=True)
        attempt = await existing_attempt(connection, course_id, "diagnostic", course_id, answers)
        if not attempt:
            if course["stage"] != "diagnostic":
                raise HTTPException(status_code=409, detail="The diagnostic is not ready.")
            feedback = grade(course["diagnostic"], answers)
            attempt = await save_attempt(connection, course_id, "diagnostic", course_id, answers, feedback)
            await connection.execute("UPDATE courses SET stage = 'planning' WHERE id = %s", (course_id,))
            await enqueue(connection, course, "plan")
            course["stage"] = "planning"
        return {"id": course_id, "stage": course["stage"], "attempt_id": attempt["id"], "feedback": attempt["feedback"]}


@router.get("/{course_id}/lessons/{lesson_id}")
async def get_lesson(course_id: UUID, lesson_id: UUID, owner: CurrentUser, pool: Database):
    async with pool.connection() as connection:
        await owned_course(connection, course_id, owner)
        lesson = await record(connection, "SELECT * FROM lessons WHERE course_id = %s AND id = %s", (course_id, lesson_id))
        if not lesson:
            raise HTTPException(status_code=404, detail="Lesson not found.")
        attempt = await record(
            connection, "SELECT feedback FROM attempts WHERE course_id = %s AND kind = 'lesson' AND target_id = %s",
            (course_id, lesson_id),
        )
        return {"lesson": public_lesson(lesson), "feedback": attempt["feedback"] if attempt else None}


@router.post("/{course_id}/lessons/{lesson_id}/attempts")
async def submit_lesson(course_id: UUID, lesson_id: UUID, body: AnswersRequest, owner: CurrentUser, pool: Database):
    answers = body.normalized()
    async with pool.connection() as connection:
        course = await owned_course(connection, course_id, owner, for_update=True)
        attempt = await existing_attempt(connection, course_id, "lesson", lesson_id, answers)
        if not attempt:
            lesson = await record(connection, "SELECT * FROM lessons WHERE course_id = %s AND id = %s", (course_id, lesson_id))
            if not lesson:
                raise HTTPException(status_code=404, detail="Lesson not found.")
            if course["current_lesson_id"] != lesson_id:
                raise HTTPException(status_code=409, detail="This lesson is not the current lesson.")
            question = lesson["body"]["check"]
            feedback = grade([question], answers)
            attempt = await save_attempt(connection, course_id, "lesson", lesson_id, answers, feedback)
            result = feedback[0]
            module_index, objective_index = lesson["module_index"], lesson["objective_index"]
            if not result["correct"] and lesson["variant"] == "instruction":
                await save_position(connection, course, "learning")
                await enqueue(connection, course, "lesson", {
                    "module_index": module_index, "objective_index": objective_index, "variant": "review",
                    "previous_answer": {
                        "prompt": question["prompt"], "options": question["options"], **result,
                    },
                })
            else:
                objective = course["outline"][module_index]["objectives"][objective_index]
                objective["status"] = "completed" if result["correct"] else "gap"
                await queue_next_lesson(connection, course)
        return {"attempt_id": attempt["id"], "feedback": attempt["feedback"], "stage": course["stage"]}


@router.post("/{course_id}/retry", status_code=202)
async def retry_generation(course_id: UUID, owner: CurrentUser, pool: Database):
    async with pool.connection() as connection:
        course = await owned_course(connection, course_id, owner, for_update=True)
        step = await record(
            connection, "SELECT * FROM generation_steps WHERE course_id = %s AND revision = %s FOR UPDATE",
            (course_id, course["revision"]),
        )
        if not step or step["state"] != "failed" or not step["retryable"]:
            raise HTTPException(status_code=409, detail="There is no failed generation step to retry.")
        await connection.execute(
            """UPDATE generation_steps SET state = 'queued', run_count = 0, error = NULL, retryable = false,
               updated_at = now() WHERE id = %s""", (step["id"],),
        )
        await defer_step(connection, step["id"])
        return {"id": course_id, "stage": course["stage"]}
