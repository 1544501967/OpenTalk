"""Video generation API: CD turntable + subtitles → mp4 (async job).

Mirrors the TTS job pattern in main.py: POST kicks off a background ffmpeg
render and returns ``{job_id}`` (202); poll ``GET /api/video/jobs/{job_id}``
until ``status=done``, then download via
``GET /api/video/{session_id}/download?size=...``.

Routes (mounted under ``/api/video`` by main.py's ``include_router``):
* ``POST /api/video/{session_id}``   multipart(``cover`` file, ``size`` form) → ``{job_id}``
* ``GET  /api/video/jobs/{job_id}``  poll status
* ``GET  /api/video/{session_id}/download?size=``  stream the rendered mp4

File layout (all under the session's transcript dir, derived from the DB
``transcript_path`` so it is CWD-agnostic): ``{id}.tts.wav`` (audio),
``{id}.tts.json`` (timeline), ``{id}.cover.png`` (uploaded cover),
``{id}.video.{size}.mp4`` (output).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from app.storage.db import get_session
from app.video import VIDEO_PRESETS, render_video

logger = logging.getLogger("opentalk.video")

router = APIRouter(prefix="/api/video", tags=["video"])

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
VIDEO_JOB_TTL_SECONDS = 600.0


class VideoJobState:
    def __init__(self, job_id: str, session_id: str, size: str, template: str = "cd") -> None:
        self.job_id = job_id
        self.session_id = session_id
        self.size = size
        self.template = template
        self.status = "pending"
        self.video_url: Optional[str] = None
        self.error: Optional[str] = None
        self.created_at = time.monotonic()
        self.finished_at: Optional[float] = None
        self.task: Optional[asyncio.Task] = None
        self.cleanup_task: Optional[asyncio.Task] = None


# Module-level registry (single-process, mirrors main.py's _TTS_JOBS).
_VIDEO_JOBS: dict[str, VideoJobState] = {}


async def _run_video_job(
    job_id: str,
    audio_path: str,
    timeline_path: str,
    cover_path: str,
    title: str,
    size: str,
    template: str,
    out_path: str,
) -> None:
    state = _VIDEO_JOBS.get(job_id)
    if state is None:  # pragma: no cover - defensive (evicted mid-flight)
        return
    try:
        await render_video(
            audio_path, timeline_path, cover_path, title, size, out_path,
            template=template,
        )
        state.video_url = (
            f"/api/video/{state.session_id}/download?template={template}&size={size}"
        )
        state.status = "done"
        logger.info(
            "video job done: job=%s session=%s size=%s",
            job_id, state.session_id, size,
        )
    except Exception as exc:
        state.status = "failed"
        state.error = str(exc) or type(exc).__name__
        logger.exception("video job failed: job=%s", job_id)
    finally:
        state.finished_at = time.monotonic()
        state.cleanup_task = asyncio.create_task(
            _cleanup_later(job_id, VIDEO_JOB_TTL_SECONDS)
        )


async def _cleanup_later(job_id: str, ttl: float) -> None:
    try:
        await asyncio.sleep(ttl)
    except asyncio.CancelledError:
        return
    _VIDEO_JOBS.pop(job_id, None)


def _resolve_title(transcript_path: Optional[str], session_id: str) -> str:
    if not transcript_path:
        return session_id
    try:
        data = json.loads(Path(transcript_path).read_text(encoding="utf-8"))
        return data.get("topic") or session_id
    except Exception:
        return session_id


def _session_assets_dir(row: dict, session_id: str) -> Path:
    """Resolve the session's transcript dir from the DB row (CWD-agnostic)."""
    transcript_path = row.get("transcript_path")
    if transcript_path:
        return Path(transcript_path).parent
    return Path("transcripts")


@router.post("/{session_id}", status_code=202)
async def start_video(
    session_id: str,
    cover: UploadFile = File(...),
    size: str = Form("9:16"),
    template: str = Form("cd"),
) -> dict:
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")
    if size not in VIDEO_PRESETS:
        raise HTTPException(
            status_code=400,
            detail=f"unknown size; expected one of {sorted(VIDEO_PRESETS)}",
        )
    if template not in {"cd", "spectrum"}:
        raise HTTPException(
            status_code=400, detail="unknown template; expected 'cd' or 'spectrum'"
        )
    row = await asyncio.to_thread(get_session, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")
    base = _session_assets_dir(row, session_id)
    audio_path = base / f"{session_id}.tts.wav"
    timeline_path = base / f"{session_id}.tts.json"
    if not audio_path.is_file():
        raise HTTPException(
            status_code=404, detail="audio not found (synthesize speech first)"
        )
    if not timeline_path.is_file():
        raise HTTPException(status_code=404, detail="timeline not found")

    cover_path = base / f"{session_id}.cover.png"
    cover_path.write_bytes(await cover.read())
    title = _resolve_title(row.get("transcript_path"), session_id)
    out_path = base / f"{session_id}.video.{template}.{size}.mp4"

    job_id = uuid.uuid4().hex
    state = VideoJobState(job_id, session_id, size, template)
    _VIDEO_JOBS[job_id] = state
    state.task = asyncio.create_task(
        _run_video_job(
            job_id,
            str(audio_path),
            str(timeline_path),
            str(cover_path),
            title,
            size,
            template,
            str(out_path),
        ),
        name=f"video[{job_id}]",
    )
    logger.info(
        "video job accepted: job=%s session=%s template=%s size=%s",
        job_id, session_id, template, size,
    )
    return {"job_id": job_id, "status": "pending", "template": template, "size": size}


@router.get("/jobs/{job_id}")
async def get_video_job(job_id: str) -> dict:
    state = _VIDEO_JOBS.get(job_id)
    if state is None:
        raise HTTPException(status_code=404, detail="video job not found")
    resp: dict = {
        "job_id": job_id,
        "status": state.status,
        "session_id": state.session_id,
        "size": state.size,
        "template": state.template,
    }
    if state.status == "done":
        resp["video_url"] = state.video_url
    elif state.status == "failed":
        resp["error"] = state.error
    return resp


@router.get("/{session_id}/download")
async def download_video(
    session_id: str, template: str = "cd", size: str = "9:16"
) -> FileResponse:
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")
    if size not in VIDEO_PRESETS:
        raise HTTPException(status_code=400, detail="invalid size")
    if template not in {"cd", "spectrum"}:
        raise HTTPException(status_code=400, detail="invalid template")
    row = await asyncio.to_thread(get_session, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")
    base = _session_assets_dir(row, session_id)
    path = base / f"{session_id}.video.{template}.{size}.mp4"
    if not path.is_file():
        raise HTTPException(
            status_code=404, detail="video not found (not rendered yet?)"
        )
    return FileResponse(
        str(path),
        media_type="video/mp4",
        filename=f"{session_id}.video.{template}.{size}.mp4",
    )


__all__ = ["router"]
