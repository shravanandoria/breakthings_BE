from uuid import UUID, uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from jobs import defer_step


async def record(connection, sql: str, parameters: tuple = ()) -> dict | None:
    cursor = await connection.execute(sql, parameters)
    return await cursor.fetchone()


async def rows(connection, sql: str, parameters: tuple = ()) -> list[dict]:
    cursor = await connection.execute(sql, parameters)
    return await cursor.fetchall()


async def owned_course(connection, course_id: UUID, owner: UUID, *, for_update: bool = False) -> dict:
    sql = "SELECT * FROM courses WHERE id = %s AND owner_id = %s"
    if for_update:
        sql += " FOR UPDATE"
    course = await record(connection, sql, (course_id, owner))
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")
    return course


async def enqueue(connection, course: dict, kind: str, arguments: dict | None = None) -> UUID:
    step_id = uuid4()
    course["revision"] += 1
    await connection.execute("UPDATE courses SET revision = %s WHERE id = %s", (course["revision"], course["id"]))
    await connection.execute(
        "INSERT INTO generation_steps (id, course_id, revision, kind, arguments) VALUES (%s, %s, %s, %s, %s)",
        (step_id, course["id"], course["revision"], kind, Jsonb(arguments or {})),
    )
    await defer_step(connection, step_id)
    return step_id


def public_question(question: dict) -> dict:
    return {key: question[key] for key in ("id", "prompt", "options")}


def public_lesson(lesson: dict | None) -> dict | None:
    if lesson is None:
        return None
    body = lesson["body"]
    return {
        "id": lesson["id"], "module_index": lesson["module_index"], "objective_index": lesson["objective_index"],
        "variant": lesson["variant"], "title": body["title"], "explanation": body["explanation"],
        "example": body["example"], "exercise": body["exercise"], "check": public_question(body["check"]),
    }


def overview(course: dict) -> dict:
    modules = course["outline"]
    statuses = [[objective["status"] for objective in module["objectives"]] for module in modules]
    resolved = sum("pending" not in module_status for module_status in statuses)
    return {
        "id": course["id"], "title": course["title"], "goal": course["goal"] or course["request"].get("goal"),
        "stage": "planning" if course["stage"] == "diagnostic" else course["stage"],
        "progress": round(100 * resolved / len(modules)) if modules else 0,
        "module_count": len(modules), "created_at": course["created_at"],
    }


async def course_detail(connection, course: dict) -> dict:
    step = await record(
        connection,
        "SELECT kind, state, retryable, error FROM generation_steps WHERE course_id = %s AND revision = %s",
        (course["id"], course["revision"]),
    )
    lessons = await rows(
        connection,
        """SELECT id, module_index, objective_index, variant, body->>'title' AS title
           FROM lessons WHERE course_id = %s ORDER BY created_at, id""",
        (course["id"],),
    )
    current = await record(connection, "SELECT * FROM lessons WHERE course_id = %s AND id = %s",
                           (course["id"], course["current_lesson_id"]))
    return {
        **overview(course), "source": {key: value for key, value in course["source"].items() if key != "outline"},
        "outline": course["outline"], "generation": step, "clarification": course["clarification"],
        "clarification_revision": course["revision"] if course["stage"] == "clarification" else None,
        "diagnostic": [],
        "lesson": public_lesson(current), "lessons": lessons,
    }


async def evidence_for(connection, course_id: UUID) -> list[dict]:
    return await rows(
        connection, "SELECT skill_key, correct FROM skill_evidence WHERE course_id = %s ORDER BY sequence",
        (course_id,),
    )


async def queue_plan(connection, course: dict) -> None:
    await connection.execute("UPDATE courses SET stage = 'planning' WHERE id = %s", (course["id"],))
    course["stage"] = "planning"
    await enqueue(connection, course, "plan")


async def queue_next_lesson(connection, course: dict) -> None:
    by_skill: dict[str, list[bool]] = {}
    for entry in await evidence_for(connection, course["id"]):
        by_skill.setdefault(entry["skill_key"], []).append(entry["correct"])

    for module_index, module in enumerate(course["outline"]):
        for objective_index, objective in enumerate(module["objectives"]):
            if objective["status"] != "pending":
                continue
            history = by_skill.get(objective["skill_key"], [])
            if objective["introductory"] and sum(history) >= 2 and history[-1]:
                objective["status"] = "skipped"
                continue
            await save_position(connection, course, "learning")
            await enqueue(connection, course, "lesson", {
                "module_index": module_index, "objective_index": objective_index, "variant": "instruction",
            })
            return
    await save_position(connection, course, "finished")


async def save_position(connection, course: dict, stage: str) -> None:
    course["stage"] = stage
    course["current_lesson_id"] = None
    await connection.execute(
        "UPDATE courses SET stage = %s, outline = %s, current_lesson_id = NULL WHERE id = %s",
        (stage, Jsonb(course["outline"]), course["id"]),
    )


def grade(questions: list[dict], answers: dict[str, int | None]) -> list[dict]:
    if {question["id"] for question in questions} != answers.keys():
        raise HTTPException(status_code=422, detail="Submit an answer or an unsure response for each question.")
    feedback = []
    for question in questions:
        selected = answers[question["id"]]
        if selected is not None and not 0 <= selected < len(question["options"]):
            raise HTTPException(status_code=422, detail="An answer option is out of range.")
        feedback.append({
            "question_id": question["id"], "skill_key": question["skill_key"], "selected_index": selected,
            "correct_index": question["correct_index"], "correct": selected == question["correct_index"],
            "explanation": question["explanation"],
        })
    return feedback


async def existing_attempt(connection, course_id: UUID, kind: str, target_id: UUID, answers: dict) -> dict | None:
    attempt = await record(
        connection, "SELECT * FROM attempts WHERE course_id = %s AND kind = %s AND target_id = %s",
        (course_id, kind, target_id),
    )
    if attempt and attempt["answers"] != answers:
        raise HTTPException(status_code=409, detail="This check was already submitted.")
    return attempt


async def save_attempt(connection, course_id: UUID, kind: str, target_id: UUID, answers: dict, feedback: list) -> dict:
    attempt_id = uuid4()
    await connection.execute(
        "INSERT INTO attempts (id, course_id, kind, target_id, answers, feedback) VALUES (%s, %s, %s, %s, %s, %s)",
        (attempt_id, course_id, kind, target_id, Jsonb(answers), Jsonb(feedback)),
    )
    for result in feedback:
        await connection.execute(
            "INSERT INTO skill_evidence (course_id, attempt_id, question_id, skill_key, correct) VALUES (%s, %s, %s, %s, %s)",
            (course_id, attempt_id, UUID(result["question_id"]), result["skill_key"], result["correct"]),
        )
    return {"id": attempt_id, "feedback": feedback}
