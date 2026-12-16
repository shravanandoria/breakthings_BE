# BreakThings backend

FastAPI serves courses and assessments. A separate Procrastinate worker uses the same PostgreSQL database to generate diagnostics, outlines, and lessons. The Next.js app can use the API documented at `http://127.0.0.1:8000/docs`.

## Run locally

1. Start a local PostgreSQL server and create the development database, or use a hosted PostgreSQL project. In `BE`, create a Python 3.12+ virtual environment and install `requirements.txt`.
2. Add the settings you need from `.env.example` to `.env`. Keep any existing OpenAI key. `DATABASE_URL` points at an empty development database through a direct or session-mode connection. The migration stores application and queue data in the `breakthings` schema. Use `SUPABASE_URL` with a Supabase project that signs access tokens with an asymmetric key. For local testing on loopback, you can set `BREAKTHINGS_DEV_USER_ID` with `SUPABASE_URL` empty.
3. Run the application migration and install the job queue schema once per new database.

   ```text
   python -m alembic upgrade head
   python worker.py --install-queue
   ```

4. Run `python main.py` and `python worker.py` in separate terminals from `BE`, using the same environment. The API binds to `127.0.0.1:8000`. In Supabase mode, send the learner’s access token as `Authorization: Bearer <access token>`.

## Try the learning loop

- `POST /v1/courses` with `{"goal":"Learn React hooks by building a search form"}`. You can provide `source_url`, `notes`, `weekly_minutes`, or `experience` (`beginner`, `some_experience`, or `experienced`). An `Idempotency-Key` header makes a create retry reuse the same course.
- Poll `GET /v1/courses/{id}`. If the course requests clarification, submit `{"reply":"..."}` to `POST /v1/courses/{id}/clarification`.
- Submit `{"answers":{"<question UUID>":0}}` to the diagnostic or lesson attempts endpoint. Include every question in the check. Use a zero-based option index or `null` for “I’m not sure.” Resubmitting the same check and answers returns the recorded result.
- Use `GET /v1/sources/youtube?url=...` to preview a public or unlisted playlist. Set `YOUTUBE_API_KEY` to enable the endpoint. Preview data is displayed separately from generation.
- Use `POST /v1/sources/udemy` with `{"url":"https://www.udemy.com/course/<slug>/"}` to test public outline extraction. It uses the indexed Udemy page and requires an exact source match. A course created with the URL can use that outline when available and can ask the learner for their goal when the outline is unavailable.
