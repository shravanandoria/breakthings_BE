import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

import learning_ai
import settings
from auth import current_user
from jobs import queue
from main import app
from sources import preview_playlist
from udemy import CourseSourceUnavailable, PublicCourseOutline, extract_public_outline


def check(skill: str, prompt: str) -> learning_ai.Question:
    return learning_ai.Question(
        prompt=prompt, options=["First", "Second", "Third", "Fourth"],
        correct_index=0, explanation="This checks the selected skill.", skill_key=skill,
    )


async def fixture_generation(schema, instructions, context):
    if schema in (learning_ai.Intake, learning_ai.Outline):
        modules = [
            learning_ai.Module(title="Prerequisites", objectives=[
                learning_ai.Objective(title="Basics", skill_key="basics", introductory=True),
            ]),
            learning_ai.Module(title="Build a form", objectives=[
                learning_ai.Objective(title="Hooks", skill_key="hooks", introductory=False),
                learning_ai.Objective(title="App", skill_key="app", introductory=False),
            ]),
        ]
        if schema is learning_ai.Outline:
            return learning_ai.Outline(modules=modules)
        clarifications = context["clarifications"]
        if context["request"]["goal"] == "Learn something new" and len(clarifications) < 2:
            questions = ["Would you like to build a web app?", "Would you like to focus on a search form?"]
            return learning_ai.Intake(title="", goal="", clarification=questions[len(clarifications)], skills=[], modules=[])
        return learning_ai.Intake(
            title="React hooks", goal="Build a search form", modules=modules,
            skills=[learning_ai.Skill(key=skill, name=skill) for skill in ("basics", "hooks", "app")],
            clarification="",
        )
    skill = context["objective"]["skill_key"]
    return learning_ai.Lesson(
        title=f"{skill} {context['variant']}", explanation="An explanation", example="A worked example",
        exercise="An exercise", check=check(skill, f"{skill} {context['variant']} question?"),
    )


class UdemySourceTest(unittest.TestCase):
    def test_exact_source_required(self):
        async def verify():
            url = "https://www.udemy.com/course/python/"
            action = SimpleNamespace(type="search", sources=[SimpleNamespace(url="https://www.udemy.com/course/other/")])
            result = SimpleNamespace(
                output=[SimpleNamespace(type="web_search_call", action=action)],
                output_parsed=PublicCourseOutline(title="Python", learning_objectives=["Write scripts"], sections=[]),
            )
            client = SimpleNamespace(responses=SimpleNamespace(parse=AsyncMock(return_value=result)))
            with self.assertRaises(CourseSourceUnavailable):
                await extract_public_outline(client, url, "test-model")
            action.sources[0].url = url + "?couponCode=example"
            outline = await extract_public_outline(client, url, "test-model")
            self.assertEqual(outline.source_url, url)

        asyncio.run(verify())


class YouTubeSourceTest(unittest.TestCase):
    def test_paginated_preview(self):
        async def verify():
            def respond(request):
                self.assertEqual(request.headers["x-goog-api-key"], "fixture-key")
                self.assertNotIn("key", request.url.params)
                position = 1 if request.url.params.get("pageToken") else 0
                body = {"items": [{"snippet": {
                    "title": f"Video {position}", "position": position, "resourceId": {"videoId": f"video{position}"},
                }}]}
                if position == 0:
                    body["nextPageToken"] = "more"
                return httpx.Response(200, json=body)

            client = httpx.AsyncClient(transport=httpx.MockTransport(respond), headers={"x-goog-api-key": "fixture-key"})
            with patch.object(settings, "YOUTUBE_API_KEY", "fixture-key"), patch("sources.httpx.AsyncClient", return_value=client):
                result = await preview_playlist("PL-example")
            self.assertEqual([item["position"] for item in result["items"]], [0, 1])
            self.assertFalse(result["truncated"])

        asyncio.run(verify())


@unittest.skipUnless(os.getenv("BREAKTHINGS_TEST_DATABASE_URL"), "requires a migrated PostgreSQL test database")
class LearningFlowTest(unittest.TestCase):
    def test_private_course_progress_and_review(self):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(self.verify_learning_flow())

    async def verify_learning_flow(self):
        owner, stranger = uuid4(), uuid4()
        actor = owner
        app.dependency_overrides[current_user] = lambda: actor
        self.addCleanup(app.dependency_overrides.clear)

        async def drain_queue():
            async with queue.open_async(pool=app.state.pool):
                await queue.run_worker_async(wait=False, listen_notify=False, install_signal_handlers=False)

        with patch.object(settings, "DATABASE_URL", os.environ["BREAKTHINGS_TEST_DATABASE_URL"]), patch.object(
            learning_ai, "generate", side_effect=fixture_generation,
        ) as generate:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                request = {"goal": "Learn React", "experience": "beginner", "weekly_minutes": 90}
                key = {"Idempotency-Key": str(uuid4())}
                created, duplicate = await asyncio.gather(*[
                    client.post("/v1/courses", json=request, headers=key) for _ in range(2)
                ])
                self.assertEqual(created.status_code, 202, created.text)
                self.assertEqual(created.json()["id"], duplicate.json()["id"])
                path = f"/v1/courses/{created.json()['id']}"

                await drain_queue()
                course = (await client.get(path)).json()
                self.assertEqual(course["stage"], "learning")
                self.assertEqual(course["diagnostic"], [])
                self.assertEqual(len(course["outline"]), 2)
                self.assertEqual(course["outline"][0]["objectives"][0]["status"], "pending")
                self.assertEqual([call.args[0] for call in generate.await_args_list],
                                 [learning_ai.Intake, learning_ai.Lesson])
                generation_request = generate.await_args_list[0].args[2]["request"]
                self.assertEqual((generation_request["experience"], generation_request["weekly_minutes"]),
                                 ("beginner", 90))
                lesson = course["lesson"]
                self.assertEqual(lesson["title"], "basics instruction")
                self.assertNotIn("correct_index", lesson["check"])
                await client.post(f"{path}/lessons/{lesson['id']}/attempts", json={"answers": {lesson["check"]["id"]: 0}})
                await drain_queue()
                lesson = (await client.get(path)).json()["lesson"]
                attempts_path = f"{path}/lessons/{lesson['id']}/attempts"
                incorrect = {"answers": {lesson["check"]["id"]: 1}}
                first, duplicate = await asyncio.gather(*[
                    client.post(attempts_path, json=incorrect) for _ in range(2)
                ])
                self.assertEqual(first.json()["attempt_id"], duplicate.json()["attempt_id"])

                await drain_queue()
                course = (await client.get(path)).json()
                self.assertEqual(len(course["lessons"]), 3)
                lesson = course["lesson"]
                self.assertEqual(lesson["variant"], "review")
                await client.post(f"{path}/lessons/{lesson['id']}/attempts", json={"answers": {lesson["check"]["id"]: None}})
                await drain_queue()
                course = (await client.get(path)).json()
                self.assertEqual(course["outline"][1]["objectives"][0]["status"], "gap")
                lesson = course["lesson"]
                await client.post(f"{path}/lessons/{lesson['id']}/attempts", json={"answers": {lesson["check"]["id"]: 0}})
                course = (await client.get(path)).json()
                self.assertEqual((course["stage"], course["progress"]), ("finished", 100))

                new_course = await client.post("/v1/courses", json=request)
                self.assertEqual(new_course.status_code, 202, new_course.text)
                next_path = f"/v1/courses/{new_course.json()['id']}"
                async with app.state.pool.connection() as connection:
                    await connection.execute(
                        "UPDATE generation_steps SET run_count = 2 WHERE course_id = %s", (new_course.json()["id"],),
                    )
                with patch.object(learning_ai, "generate", side_effect=learning_ai.GenerationUnavailable(
                    "Temporary provider problem", retryable=True,
                )):
                    await drain_queue()
                failed = (await client.get(next_path)).json()
                self.assertEqual((failed["generation"]["state"], failed["generation"]["retryable"]), ("failed", True))
                self.assertEqual((await client.post(next_path + "/retry")).status_code, 202)
                await drain_queue()
                new_course = (await client.get(next_path)).json()
                self.assertEqual(new_course["lesson"]["title"], "basics instruction")
                self.assertEqual(new_course["progress"], 0)

                broad = await client.post("/v1/courses", json={"goal": "Learn something new", "experience": "experienced"})
                broad_path = f"/v1/courses/{broad.json()['id']}"
                await drain_queue()
                pending = (await client.get(broad_path)).json()
                self.assertEqual(pending["stage"], "clarification")
                self.assertEqual(pending["outline"], [])
                self.assertEqual(pending["diagnostic"], [])
                reply = "Yes"
                first_reply = {"reply": reply, "clarification_revision": pending["clarification_revision"]}
                generate.reset_mock()
                clarified = await client.post(broad_path + "/clarification", json=first_reply)
                self.assertEqual(clarified.status_code, 202, clarified.text)
                await drain_queue()
                follow_up = (await client.get(broad_path)).json()
                self.assertEqual(follow_up["stage"], "clarification")
                self.assertNotEqual(follow_up["clarification_revision"], first_reply["clarification_revision"])
                self.assertEqual(follow_up["diagnostic"], [])
                replay = await client.post(broad_path + "/clarification", json=first_reply)
                self.assertEqual(replay.status_code, 202, replay.text)
                self.assertEqual(replay.json()["stage"], "clarification")
                stale = await client.post(broad_path + "/clarification", json={**first_reply, "reply": "No"})
                self.assertEqual(stale.status_code, 409)
                second_reply = {"reply": reply, "clarification_revision": follow_up["clarification_revision"]}
                clarified = await client.post(broad_path + "/clarification", json=second_reply)
                self.assertEqual(clarified.status_code, 202, clarified.text)
                await drain_queue()
                course = (await client.get(broad_path)).json()
                self.assertEqual(course["stage"], "learning")
                self.assertIsNone(course["clarification"])
                self.assertIsNone(course["clarification_revision"])
                self.assertEqual(course["diagnostic"], [])
                self.assertEqual(len(course["outline"]), 2)
                self.assertEqual([call.args[0] for call in generate.await_args_list],
                                 [learning_ai.Intake, learning_ai.Intake, learning_ai.Lesson])
                self.assertEqual(generate.await_args_list[1].args[2]["clarifications"], [
                    {"question": pending["clarification"], "reply": reply},
                    {"question": follow_up["clarification"], "reply": reply},
                ])

                legacy_id, alias_id = uuid4(), uuid4()
                stored_question = {"id": str(uuid4()), **check("basics", "Old skill check?").model_dump()}
                async with app.state.pool.connection() as connection:
                    for course_id in (legacy_id, alias_id):
                        await connection.execute(
                            """INSERT INTO courses (id, owner_id, request, source, goal, intake_reply, stage, skills, diagnostic)
                               SELECT %s, owner_id, request, source, goal, intake_reply, 'diagnostic', skills, %s
                               FROM courses WHERE id = %s""",
                            (course_id, Jsonb([stored_question]), broad.json()["id"]),
                        )
                legacy_path = f"/v1/courses/{legacy_id}"
                alias_path = f"/v1/courses/{alias_id}"
                actor = stranger
                self.assertEqual((await client.get(legacy_path)).status_code, 404)
                self.assertEqual((await client.post(alias_path + "/diagnostic")).status_code, 404)
                actor = owner

                for opened in await asyncio.gather(client.get(legacy_path), client.get(legacy_path)):
                    self.assertEqual(opened.status_code, 200, opened.text)
                    detail = opened.json()
                    self.assertEqual(detail["stage"], "planning")
                    self.assertEqual(detail["generation"]["kind"], "plan")
                    self.assertEqual(detail["diagnostic"], [])
                for suffix in ("/diagnostic", "/plan"):
                    planned = await client.post(alias_path + suffix)
                    self.assertEqual(planned.status_code, 202, planned.text)
                    self.assertEqual(planned.json(), {"id": str(alias_id), "stage": "planning"})
                self.assertEqual((await client.post(legacy_path + "/clarification", json={"reply": reply})).json()["stage"],
                                 "planning")
                generate.reset_mock()
                await drain_queue()
                for resumed_path in (legacy_path, alias_path):
                    detail = (await client.get(resumed_path)).json()
                    self.assertEqual(detail["stage"], "learning")
                    self.assertEqual(len(detail["outline"]), 2)
                    self.assertEqual(detail["diagnostic"], [])
                self.assertEqual(sum(call.args[0] is learning_ai.Outline for call in generate.await_args_list), 2)

                actor = stranger
                self.assertEqual((await client.get(path)).status_code, 404)
                self.assertEqual((await client.get(f"{path}/lessons/{lesson['id']}")).status_code, 404)
                self.assertEqual((await client.get("/v1/courses")).json()["courses"], [])
