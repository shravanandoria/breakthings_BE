import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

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
    if schema is learning_ai.Intake:
        return learning_ai.Intake(
            title="React hooks", goal="Build a search form", clarification="",
            skills=[learning_ai.Skill(key=skill, name=skill) for skill in ("basics", "hooks", "app")],
            diagnostic=[check("basics", "Variable scope?"), check("basics", "Array mapping?"),
                        check("hooks", "Effect timing?"), check("app", "Form updates?")],
        )
    if schema is learning_ai.Outline:
        return learning_ai.Outline(modules=[
            learning_ai.Module(title="Prerequisites", objectives=[
                learning_ai.Objective(title="Basics", skill_key="basics", introductory=True),
            ]),
            learning_ai.Module(title="Build a form", objectives=[
                learning_ai.Objective(title="Hooks", skill_key="hooks", introductory=False),
                learning_ai.Objective(title="App", skill_key="app", introductory=False),
            ]),
        ])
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
        ):
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                request = {"goal": "Learn React hooks"}
                key = {"Idempotency-Key": str(uuid4())}
                created, duplicate = await asyncio.gather(*[
                    client.post("/v1/courses", json=request, headers=key) for _ in range(2)
                ])
                self.assertEqual(created.status_code, 202, created.text)
                self.assertEqual(created.json()["id"], duplicate.json()["id"])
                path = f"/v1/courses/{created.json()['id']}"

                await drain_queue()
                diagnostic = (await client.get(path)).json()["diagnostic"]
                self.assertEqual(len(diagnostic), 4)
                self.assertNotIn("correct_index", diagnostic[0])
                answers = {"answers": {question["id"]: 0 for question in diagnostic}}
                response = await client.post(path + "/diagnostic", json=answers)
                self.assertEqual(response.status_code, 202, response.text)
                duplicate = await client.post(path + "/diagnostic", json=answers)
                self.assertEqual(duplicate.json()["attempt_id"], response.json()["attempt_id"])

                await drain_queue()
                course = (await client.get(path)).json()
                self.assertEqual(course["outline"][0]["objectives"][0]["status"], "skipped")
                self.assertEqual(course["progress"], 50)
                lesson = course["lesson"]
                self.assertNotIn("correct_index", lesson["check"])
                attempts_path = f"{path}/lessons/{lesson['id']}/attempts"
                incorrect = {"answers": {lesson["check"]["id"]: 1}}
                first, duplicate = await asyncio.gather(*[
                    client.post(attempts_path, json=incorrect) for _ in range(2)
                ])
                self.assertEqual(first.json()["attempt_id"], duplicate.json()["attempt_id"])

                await drain_queue()
                course = (await client.get(path)).json()
                self.assertEqual(len(course["lessons"]), 2)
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
                diagnostic = (await client.get(next_path)).json()["diagnostic"]
                await client.post(next_path + "/diagnostic", json={
                    "answers": {question["id"]: 1 for question in diagnostic},
                })
                await drain_queue()
                new_course = (await client.get(next_path)).json()
                self.assertEqual(new_course["lesson"]["title"], "basics instruction")
                self.assertEqual(new_course["progress"], 0)

                actor = stranger
                self.assertEqual((await client.get(path)).status_code, 404)
                self.assertEqual((await client.get(f"{path}/lessons/{lesson['id']}")).status_code, 404)
                self.assertEqual((await client.get("/v1/courses")).json()["courses"], [])
