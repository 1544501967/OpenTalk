"""Session-history HTTP API (SQLite-backed).

Browse / search / replay / delete past sessions. The wav bytes live on disk
under ``transcripts/``; SQLite stores only the path, so list/detail stay
cheap (plan decision: no BLOBs).

All sqlite access is dispatched to a worker thread via ``asyncio.to_thread``
so the FastAPI event loop is never blocked (see :mod:`app.storage.db`).

Routes (mounted under ``/api/sessions`` by main.py's ``include_router``):

* ``GET    /api/sessions``                  — list + search (``q``, ``template``)
* ``GET    /api/sessions/{session_id}``     — detail (transcript JSON + meta)
* ``GET    /api/sessions/{session_id}/audio`` — stream synthesized wav
* ``DELETE /api/sessions/{session_id}``     — drop DB row + transcript/audio files

Route-order note: ``{session_id}`` matches exactly one path segment, so it
cannot shadow ``{session_id}/audio`` (two segments). Order is therefore not
load-bearing, but ``/audio`` is declared before the generic detail route as a
defensive habit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional

import jsonschema
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import ValidationError as PydanticValidationError

from app.storage.db import (
    count_sessions,
    delete_session,
    get_session,
    list_sessions,
    update_audio_path,
    update_segment_count,
)
from app.transcript.editor import (
    EditorPayload,
    _atomic_write_json,
    _unlink_safe,
    rebuild_transcript,
)
from app.transcript.exporter import _load_schema, _strip_debug_fields
from app.transcript.schema import SessionTranscript

logger = logging.getLogger("opentalk.sessions")

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

# Same conservative whitelist main.py uses for transcript ids — blocks path
# traversal in the audio FileResponse.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def _has_audio(row: Optional[dict]) -> bool:
    return bool(row and row.get("audio_path"))


def _require_valid_session_id(session_id: str) -> None:
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")


@router.get("")
async def list_sessions_endpoint(
    q: Optional[str] = None,
    template: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List sessions newest-first with optional ``q`` (topic) / ``template`` filters.

    Returns ``{sessions: [...], total}`` where ``total`` reflects the filtered
    count (so the client can render pagination).
    """
    rows = await asyncio.to_thread(
        list_sessions, q=q, template=template, limit=limit, offset=offset
    )
    total = await asyncio.to_thread(count_sessions, q=q, template=template)
    sessions = [
        {
            "session_id": r["session_id"],
            "topic": r.get("topic"),
            "template": r.get("template"),
            "created_at": r.get("created_at"),
            "duration_seconds": r.get("duration_seconds"),
            "segment_count": r.get("segment_count"),
            "interruption_count": r.get("interruption_count"),
            "has_audio": _has_audio(r),
        }
        for r in rows
    ]
    return {"sessions": sessions, "total": total}


@router.get("/{session_id}/audio")
async def get_session_audio(session_id: str) -> FileResponse:
    """Stream the synthesized wav for ``session_id``.

    * 400 — invalid ``session_id``.
    * 404 — session unknown, no audio recorded, or the wav file is missing
            on disk (e.g. deleted out of band).
    """
    _require_valid_session_id(session_id)
    row = await asyncio.to_thread(get_session, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")
    audio_path = row.get("audio_path")
    if not audio_path:
        raise HTTPException(status_code=404, detail="audio not available")
    if not Path(audio_path).is_file():
        raise HTTPException(status_code=404, detail="audio file missing")
    return FileResponse(audio_path, media_type="audio/wav")


@router.get("/{session_id}")
async def get_session_endpoint(session_id: str) -> dict:
    """Return one session's metadata + transcript JSON.

    * 400 — invalid ``session_id``.
    * 404 — session unknown.
    * 200 — ``{session_id, topic, template, created_at, duration_seconds,
      segment_count, interruption_count, config, fallback_count, has_audio,
      audio_url, transcript}``. ``transcript`` is ``null`` if the file was
      removed out of band; ``audio_url`` is ``null`` when no wav exists.
    """
    _require_valid_session_id(session_id)
    row = await asyncio.to_thread(get_session, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")

    transcript = await asyncio.to_thread(_load_transcript, row.get("transcript_path"))
    config_raw = row.get("config_json")
    try:
        config = json.loads(config_raw) if config_raw else None
    except (TypeError, ValueError):
        logger.warning("corrupt config_json for session=%s", session_id)
        config = None

    audio_url = (
        f"/api/sessions/{session_id}/audio" if _has_audio(row) else None
    )
    return {
        "session_id": row["session_id"],
        "topic": row.get("topic"),
        "template": row.get("template"),
        "created_at": row.get("created_at"),
        "duration_seconds": row.get("duration_seconds"),
        "segment_count": row.get("segment_count"),
        "interruption_count": row.get("interruption_count"),
        "config": config,
        "fallback_count": row.get("fallback_count"),
        "has_audio": _has_audio(row),
        "audio_url": audio_url,
        "transcript": transcript,
    }


@router.put("/{session_id}/transcript")
async def update_transcript_endpoint(
    session_id: str, payload: EditorPayload
) -> dict:
    """Overwrite the session's transcript JSON with the edited messages.

    Receives the front-end's parsed edit (``{messages: [{speaker,
    segments:[{text}]}]}``), rebuilds a full transcript dict via
    :func:`rebuild_transcript` (preserving template/config/agents/
    interruptions/metrics), validates it, and atomically writes it back.

    Side effects: a stale ``{id}.tts.wav`` is removed and the history row's
    ``audio_path`` is cleared (the old audio no longer matches the edited
    text); ``segment_count`` is refreshed.

    * 400 — invalid ``session_id``, empty payload, or payload that fails
            model/schema validation.
    * 404 — session unknown, no transcript path on record, or transcript file
            missing/corrupt on disk.
    * 200 — ``{ok: true, segment_count, wav_cleared}``.
    """
    _require_valid_session_id(session_id)
    row = await asyncio.to_thread(get_session, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")
    transcript_path = row.get("transcript_path")
    if not transcript_path:
        raise HTTPException(status_code=404, detail="transcript not available")
    original = await asyncio.to_thread(_load_transcript, transcript_path)
    if original is None:
        raise HTTPException(status_code=404, detail="transcript file missing")

    try:
        rebuilt = rebuild_transcript(original, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        SessionTranscript.model_validate(rebuilt)
    except PydanticValidationError:
        raise HTTPException(status_code=400, detail="invalid transcript payload")

    production = _strip_debug_fields(rebuilt)
    try:
        jsonschema.validate(production, _load_schema())
    except jsonschema.ValidationError:
        # Unreachable after model_validate; surface as a server error regardless.
        raise HTTPException(status_code=500, detail="transcript schema validation failed")

    await asyncio.to_thread(_atomic_write_json, Path(transcript_path), production)

    # Drop any stale synthesized audio so the history player cannot serve
    # audio for the pre-edit text, then clear the row's audio_path to match.
    wav_path = Path(transcript_path).parent / f"{session_id}.tts.wav"
    wav_cleared = await asyncio.to_thread(_unlink_safe, str(wav_path))
    await asyncio.to_thread(update_audio_path, session_id, None, None)

    seg_count = sum(len(m["segments"]) for m in production["messages"])
    await asyncio.to_thread(update_segment_count, session_id, seg_count)

    return {"ok": True, "segment_count": seg_count, "wav_cleared": wav_cleared}


@router.delete("/{session_id}")
async def delete_session_endpoint(session_id: str) -> dict:
    """Delete the DB row + its transcript/audio files.

    * 400 — invalid ``session_id``.
    * 404 — session unknown (delete is otherwise idempotent over files).
    * 200 — ``{ok: true}``.
    """
    _require_valid_session_id(session_id)
    ok = await asyncio.to_thread(delete_session, session_id)
    if not ok:
        raise HTTPException(status_code=404, detail="session not found")
    return {"ok": True}


def _load_transcript(transcript_path: Optional[str]) -> Optional[dict]:
    """Read + parse the transcript JSON. Returns ``None`` if absent/corrupt.

    Runs inside ``asyncio.to_thread`` (caller's responsibility) since file
    IO would otherwise block the event loop.
    """
    if not transcript_path:
        return None
    path = Path(transcript_path)
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("could not read transcript at %s: %s", transcript_path, exc)
        return None


__all__ = ["router"]
