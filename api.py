"""
FastAPI service for ktv stream resolver.
Deploy to Render Free tier.

Endpoints:
- GET  /health                    - Health check
- GET  /resolve                   - Synchronous resolve (may timeout on free tier)
- GET  /resolve-async             - Start async job, returns job_id
- GET  /job/{job_id}              - Poll job status/result
- GET  /play/{tmdb_id}            - Direct redirect to variant playlist URL
"""
import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, JSONResponse
from pydantic import BaseModel, Field

from cinesrc_core import resolve_stream


def to_showbox_links(result: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Convert resolver variants to Showbox-compatible links array."""
    links = []
    for v in result.get("variants", []):
        links.append({
            "url": v.get("url"),
            "quality": v.get("resolution") or v.get("name") or "Auto",
            "name": v.get("name") or v.get("resolution") or "Auto",
            "size": "",
            "speed": "",
            "bandwidth": v.get("bandwidth", 0),
            "type": "hls",
        })
    # Ensure at least one link
    if not links and result.get("variant_url"):
        links.append({
            "url": result["variant_url"],
            "quality": result.get("variant_name") or "Auto",
            "name": result.get("variant_name") or "Auto",
            "size": "",
            "speed": "",
            "type": "hls",
        })
    return links


# Simple file-backed job store (survives worker restart on Render)
JOBS_DIR = os.environ.get("JOBS_DIR", "/tmp/ktv-jobs")
os.makedirs(JOBS_DIR, exist_ok=True)
jobs: Dict[str, Dict] = {}

# Prevent concurrent Playwright runs (memory safety on 512MB)
resolve_lock = asyncio.Lock()


def _job_path(job_id: str) -> str:
    safe = "".join(c for c in job_id if c.isalnum() or c in "-_")
    return os.path.join(JOBS_DIR, f"{safe}.json")


def _save_job(job_id: str, data: Dict[str, Any]) -> None:
    jobs[job_id] = data
    try:
        with open(_job_path(job_id), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def _load_job(job_id: str) -> Optional[Dict[str, Any]]:
    if job_id in jobs:
        return jobs[job_id]
    p = _job_path(job_id)
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            jobs[job_id] = data
            return data
        except Exception:
            return None
    return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


app = FastAPI(
    title="KTV Stream Resolver",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)

# Allow website (GitHub Pages / any origin) to call this API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# â”€â”€â”€ Models â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class StreamResponse(BaseModel):
    tmdb_id: str
    media_type: str
    season: Optional[int] = None
    episode: Optional[int] = None
    quality: str
    master_url: str
    variant_url: str
    variant_name: str
    variant_playlist: str
    variants: list[Dict[str, Any]]
    # Showbox-compatible links array (for KTV website player)
    links: list[Dict[str, Any]] = []


class JobCreate(BaseModel):
    tmdb_id: str
    media_type: str = "movie"
    season: Optional[int] = None
    episode: Optional[int] = None
    quality: str = "best"


class JobStatus(BaseModel):
    job_id: str
    status: str  # pending, done, error
    result: Optional[StreamResponse] = None
    error: Optional[str] = None


class PlayQuery(BaseModel):
    tmdb_id: str
    media_type: str = "movie"
    season: Optional[int] = None
    episode: Optional[int] = None
    quality: str = "best"


# â”€â”€â”€ Endpoints â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.get("/health")
async def health():
    return {"status": "ok", "service": "ktv-stream-resolver"}


@app.get("/resolve", response_model=StreamResponse)
async def resolve_sync(
    tmdb_id: str = Query(..., description="TMDB ID (e.g., 969681)"),
    media_type: str = Query("movie", pattern="^(movie|tv)$"),
    season: Optional[int] = Query(None, ge=1, le=50),
    episode: Optional[int] = Query(None, ge=1, le=500),
    quality: str = Query("best", pattern="^(best|worst|1080p|720p|480p)$"),
):
    """
    Synchronous resolve - may hit 30s timeout on Render Free tier.
    Use /resolve-async for production.
    """
    if media_type == "tv" and (season is None or episode is None):
        raise HTTPException(400, "TV requires season and episode")

    try:
        async with resolve_lock:
            result = await resolve_stream(tmdb_id, media_type, season, episode, quality)
        result["links"] = to_showbox_links(result)
        return StreamResponse(**result)
    except Exception as e:
        raise HTTPException(500, f"Resolution failed: {e}")


@app.post("/resolve-async", response_model=JobStatus)
async def resolve_async(job: JobCreate):
    """
    Start async resolution job. Returns job_id immediately.
    Poll /job/{job_id} until status=done.
    """
    if job.media_type == "tv" and (job.season is None or job.episode is None):
        raise HTTPException(400, "TV requires season and episode")

    job_id = str(uuid.uuid4())
    _save_job(job_id, {"job_id": job_id, "status": "pending", "result": None, "error": None, "created_at": time.time()})

    async def worker():
        try:
            async with resolve_lock:
                result = await resolve_stream(
                    job.tmdb_id, job.media_type, job.season, job.episode, job.quality
                )
            result["links"] = to_showbox_links(result)
            _save_job(job_id, {
                "job_id": job_id,
                "status": "done",
                "result": StreamResponse(**result).model_dump(),
                "error": None,
            })
        except Exception as e:
            _save_job(job_id, {
                "job_id": job_id,
                "status": "error",
                "result": None,
                "error": str(e),
            })

    asyncio.create_task(worker())
    return JobStatus(**_load_job(job_id))


@app.get("/job/{job_id}", response_model=JobStatus)
async def get_job(job_id: str):
    """Poll job status."""
    data = _load_job(job_id)
    if not data:
        raise HTTPException(404, "Job not found")
    return JobStatus(**data)


@app.get("/play/{tmdb_id}")
async def play_redirect(
    tmdb_id: str,
    media_type: str = Query("movie", pattern="^(movie|tv)$"),
    season: Optional[int] = Query(None, ge=1),
    episode: Optional[int] = Query(None, ge=1),
    quality: str = Query("best", pattern="^(best|worst|1080p|720p|480p)$"),
):
    """
    Direct redirect to variant playlist URL.
    Use in VLC/mpv: vlc https://your-host/play/969681
    """
    if media_type == "tv" and (season is None or episode is None):
        raise HTTPException(400, "TV requires season and episode")

    try:
        async with resolve_lock:
            result = await resolve_stream(tmdb_id, media_type, season, episode, quality)
        variant_url = result["variant_url"]
        # Return JSON with URL (clients can follow redirect if needed)
        return {"variant_url": variant_url, "redirect": variant_url}
    except Exception as e:
        raise HTTPException(500, f"Resolution failed: {e}")


@app.get("/stream")
async def stream_link(
    tmdb_id: str = Query(..., description="TMDB movie or TV ID"),
    type: str = Query("movie", pattern="^(movie|tv)$", description="movie or tv"),
    season: Optional[int] = Query(None, ge=1, description="Season number (TV only)"),
    episode: Optional[int] = Query(None, ge=1, description="Episode number (TV only)"),
    quality: str = Query("best", pattern="^(best|worst|1080p|720p|480p)$"),
):
    """
    Simple endpoint: give TMDB ID (+ season/episode for TV) -> get streaming link.
    Example: /stream?tmdb_id=969681&type=movie
    Example: /stream?tmdb_id=1399&type=tv&season=1&episode=1
    """
    media_type = type
    if media_type == "tv" and (season is None or episode is None):
        raise HTTPException(400, "TV requires season and episode")

    try:
        async with resolve_lock:
            result = await resolve_stream(tmdb_id, media_type, season, episode, quality)
        return {
            "ok": True,
            "tmdb_id": tmdb_id,
            "type": media_type,
            "season": season,
            "episode": episode,
            "quality": result["variant_name"],
            "url": result["variant_url"],
            "links": to_showbox_links(result),
        }
    except Exception as e:
        raise HTTPException(500, f"Resolution failed: {e}")


@app.get("/api/resolve")
async def api_resolve_compat(
    tmdb_id: str = Query(..., description="TMDB movie or TV ID"),
    type: str = Query("movie", pattern="^(movie|tv)$"),
    season: Optional[int] = Query(None, ge=1),
    episode: Optional[int] = Query(None, ge=1),
    quality: str = Query("best", pattern="^(best|worst|1080p|720p|480p)$"),
):
    """
    Showbox-compatible resolver endpoint for KTV website.
    Returns: { ok, links: [{url,quality,name,...}], url }
    """
    media_type = type
    if media_type == "tv" and (season is None or episode is None):
        raise HTTPException(400, "TV requires season and episode")
    try:
        async with resolve_lock:
            result = await resolve_stream(tmdb_id, media_type, season, episode, quality)
        links = to_showbox_links(result)
        return {
            "ok": True,
            "tmdb_id": tmdb_id,
            "type": media_type,
            "season": season,
            "episode": episode,
            "url": result["variant_url"],
            "links": links,
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e), "links": []})


# â”€â”€â”€ CLI Test â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=10000)


