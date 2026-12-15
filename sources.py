import re
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import HTTPException

import settings
from udemy import UDEMY_HOSTS, canonical_course_url


YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
PLAYLIST_API = "https://www.googleapis.com/youtube/v3/playlistItems"


def playlist_id(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
        ids = parse_qs(parts.query, max_num_fields=30).get("list", [])
    except ValueError as exc:
        raise ValueError("Enter a valid HTTPS YouTube playlist URL.") from exc
    if parts.scheme != "https" or parts.netloc.lower() not in YOUTUBE_HOSTS or len(ids) != 1:
        raise ValueError("Enter a valid HTTPS YouTube playlist URL.")
    if not PLAYLIST_ID.fullmatch(ids[0]):
        raise ValueError("Enter a valid YouTube playlist ID.")
    return ids[0]


def normalize_source(url: str | None) -> dict:
    if url is None:
        return {"type": "prompt"}
    if urlsplit(url).netloc.lower() in UDEMY_HOSTS:
        return {"type": "udemy", "url": canonical_course_url(url)}
    identifier = playlist_id(url)
    return {"type": "youtube", "url": f"https://www.youtube.com/playlist?list={identifier}"}


async def preview_playlist(identifier: str) -> dict:
    if not settings.YOUTUBE_API_KEY:
        raise HTTPException(status_code=503, detail="YouTube preview is not configured.")

    items = []
    page_token = None
    async with httpx.AsyncClient(timeout=10, headers={"x-goog-api-key": settings.YOUTUBE_API_KEY}) as client:
        for _ in range(2):
            params = {"part": "snippet", "playlistId": identifier, "maxResults": 50}
            if page_token:
                params["pageToken"] = page_token
            try:
                result = await client.get(PLAYLIST_API, params=params)
                if result.status_code == 404:
                    raise HTTPException(status_code=404, detail="The playlist is unavailable.")
                result.raise_for_status()
                data = result.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise HTTPException(status_code=502, detail="YouTube could not return a playlist preview.") from exc
            for entry in data.get("items", []):
                snippet = entry["snippet"]
                video_id = snippet.get("resourceId", {}).get("videoId")
                if video_id and snippet["title"] not in {"Private video", "Deleted video"}:
                    items.append({"title": snippet["title"], "video_id": video_id, "position": snippet["position"]})
            page_token = data.get("nextPageToken")
            if not page_token:
                break
    return {"playlist_id": identifier, "items": items, "truncated": bool(page_token)}
