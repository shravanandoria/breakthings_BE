import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from openai import APIError, AsyncOpenAI, ContentFilterFinishReasonError, LengthFinishReasonError
from pydantic import BaseModel, Field, ValidationError

import settings
from auth import CurrentUser
from courses import router as courses_router
from db import open_pool
from sources import playlist_id, preview_playlist
from udemy import CourseSourceUnavailable, UdemyImport, canonical_course_url, extract_public_outline


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.pool = None
    if settings.DATABASE_URL:
        async with open_pool() as pool:
            application.state.pool = pool
            yield
    else:
        yield


app = FastAPI(title="BreakThings API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.WEB_ORIGINS if origin.strip()],
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)
app.include_router(courses_router)


class UdemyRequest(BaseModel):
    url: str = Field(max_length=2048)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/v1/sources/youtube", tags=["Sources"])
async def get_playlist(url: Annotated[str, Query(max_length=2048)], owner: CurrentUser):
    try:
        identifier = playlist_id(url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await preview_playlist(identifier)


@app.post("/v1/sources/udemy", response_model=UdemyImport, tags=["Sources"])
async def import_udemy_course(request: UdemyRequest, owner: CurrentUser) -> UdemyImport:
    try:
        course_url = canonical_course_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not settings.OPENAI_API_KEY:
        raise HTTPException(status_code=503, detail="OpenAI is not configured.")

    try:
        async with AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=60, max_retries=0) as client:
            return await extract_public_outline(client, course_url, settings.OPENAI_MODEL)
    except CourseSourceUnavailable as exc:
        raise HTTPException(
            status_code=404, detail="The public outline for this Udemy course could not be verified."
        ) from exc
    except (APIError, ContentFilterFinishReasonError, LengthFinishReasonError, ValidationError) as exc:
        raise HTTPException(status_code=502, detail="The outline service could not finish the request.") from exc


if __name__ == "__main__":
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000))
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(server.serve())
