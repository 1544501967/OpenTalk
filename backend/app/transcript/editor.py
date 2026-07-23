"""Transcript text-editor support (manual segment fix-up).

LLM streaming segmentation (``sentence_stream``) occasionally cuts a sentence
mid-thought — an idle gap between tokens emits ``"超级"`` and ``"模式识别机"``
as two segments. This module powers the manual fix-up: users edit the
transcript as a flat text block (one ``[speaker] text`` line per 朗读单元) in
the front-end, and ``PUT /api/sessions/{id}/transcript`` calls
:func:`rebuild_transcript` to produce a new transcript dict that preserves
every field the session needs (``template`` / ``config`` / ``agents`` /
``interruptions`` / ``metrics``) while replacing ``messages`` with the edited,
re-split content.

This module is deliberately pure (no FastAPI / no IO) so it unit-tests in
isolation. The endpoint layer (:mod:`app.routers.sessions`) owns validation,
the atomic write, and the DB side-effects.

TTS only consumes ``template`` + ``messages[].id/speaker`` +
``segments[].text`` (see ``app.tts.synthesizer.synthesize_transcript``); the
``event_seq`` / ``config_version`` / ``is_candidate_point`` / ``forced_split``
fields regenerated here are schema-required metadata that TTS ignores.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel


# ---------------------------------------------------------------------------
# Request body (PUT /api/sessions/{id}/transcript)
# ---------------------------------------------------------------------------


class EditorSegment(BaseModel):
    """One edited 朗读单元 — one ``[speaker] text`` line in the textarea."""

    text: str = ""


class EditorMessage(BaseModel):
    """One edited message: a speaker + its segments (typically one per line)."""

    speaker: str
    segments: list[EditorSegment]


class EditorPayload(BaseModel):
    """Body of the transcript-edit PUT endpoint."""

    messages: list[EditorMessage]


# ---------------------------------------------------------------------------
# rebuild_transcript
# ---------------------------------------------------------------------------


def _speaker_role_map(original: dict[str, Any]) -> dict[str, str]:
    """Build ``{speaker: role}`` from the original transcript.

    Message-level roles win over the ``agents`` roster because they reflect
    the speaker actually used at production time. Callers fall back to the
    speaker id itself via ``role_map.get(speaker, speaker)``.
    """
    role_map: dict[str, str] = {}
    for agent in original.get("agents") or []:
        if isinstance(agent, dict):
            aid = agent.get("id")
            arole = agent.get("role")
            if aid and arole:
                role_map.setdefault(str(aid), str(arole))
    for msg in original.get("messages") or []:
        if isinstance(msg, dict):
            spk = msg.get("speaker")
            role = msg.get("role")
            if spk and role:
                role_map[str(spk)] = str(role)  # message-level wins
    return role_map


def _original_timestamps(original: dict[str, Any]) -> list[float]:
    """Collect the original messages' timestamps, in order."""
    out: list[float] = []
    for msg in original.get("messages") or []:
        if isinstance(msg, dict) and isinstance(msg.get("timestamp"), (int, float)):
            out.append(float(msg["timestamp"]))
    return out


def _config_version_of(original: dict[str, Any]) -> int:
    """Snapshot ``InterruptConfig.version`` from the original (≥1, default 1)."""
    config = original.get("config")
    if isinstance(config, dict):
        try:
            v = int(config.get("version") or 1)
        except (TypeError, ValueError):
            v = 1
        return v if v >= 1 else 1
    return 1


def rebuild_transcript(original: dict[str, Any], payload: EditorPayload) -> dict[str, Any]:
    """Return a NEW transcript dict with ``messages`` replaced by ``payload``.

    Top-level ``session_id / topic / template / config / agents /
    interruptions / metrics`` are preserved from ``original`` (shallow copy).
    Each new message is filled with regenerated schema-required fields:
    ``id`` (``m{i}``), ``role`` (from the original speaker→role map, else the
    speaker id), ``timestamp`` (reused from the original slot list in order,
    extended past the end by +1.0s each, starting at 0.0 when none exist),
    ``content`` (segment texts joined by spaces), and safe defaults for the
    interruption bookkeeping fields. Each segment gets a contiguous ``order``
    within its message, a globally monotonic ``event_seq`` (from 0), the
    original ``config_version``, and ``is_candidate_point=forced_split=False``.

    Raises ``ValueError`` if ``payload.messages`` is empty (nothing to save).
    """
    if not payload.messages:
        raise ValueError("no messages in edit payload")

    role_map = _speaker_role_map(original)
    orig_timestamps = _original_timestamps(original)
    config_version = _config_version_of(original)
    n_orig_ts = len(orig_timestamps)
    last_orig_ts = orig_timestamps[-1] if orig_timestamps else 0.0

    new_messages: list[dict[str, Any]] = []
    event_seq = 0
    for i, emsg in enumerate(payload.messages, start=1):
        segments: list[dict[str, Any]] = []
        content_parts: list[str] = []
        for order, eseg in enumerate(emsg.segments):
            text = eseg.text or ""
            segments.append(
                {
                    "order": order,
                    "text": text,
                    "is_candidate_point": False,
                    "event_seq": event_seq,
                    "config_version": config_version,
                    "forced_split": False,
                }
            )
            event_seq += 1
            if text:
                content_parts.append(text)
        # Reuse original timestamp slots in order; past the end, step +1.0s
        # from the last original timestamp; from 0.0 when none existed.
        if i - 1 < n_orig_ts:
            timestamp = orig_timestamps[i - 1]
        elif n_orig_ts:
            timestamp = last_orig_ts + 1.0 * (i - n_orig_ts)
        else:
            timestamp = float(i - 1)
        speaker = emsg.speaker
        new_messages.append(
            {
                "id": f"m{i}",
                "speaker": speaker,
                "role": role_map.get(speaker, speaker),
                "content": " ".join(content_parts),
                "segments": segments,
                "interrupted": False,
                "interrupted_after_segment": None,
                "dropped_segments": 0,
                "timestamp": timestamp,
            }
        )

    out = dict(original)  # shallow copy; preserves all top-level keys we don't touch
    out["messages"] = new_messages
    return out


# ---------------------------------------------------------------------------
# IO helpers (used by the endpoint layer)
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    """Atomically write ``obj`` as UTF-8 JSON (``indent=2`` + trailing newline).

    Mirrors the on-disk format :func:`app.transcript.exporter.export` writes,
    but via ``tempfile.mkstemp`` + ``os.replace`` so a crash mid-write never
    leaves a truncated transcript behind (the exporter's own write is
    non-atomic — acceptable at session end, not for an in-place edit).
    """
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _unlink_safe(path_str: "str | os.PathLike[str]") -> bool:
    """Delete a file, ignoring "missing". Returns True if a file was removed.

    Best-effort: other OS errors are swallowed (return False) so transcript
    save never fails solely because a stale wav could not be unlinked.
    """
    try:
        Path(path_str).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:  # pragma: no cover - best-effort
        return False


__all__ = [
    "EditorSegment",
    "EditorMessage",
    "EditorPayload",
    "rebuild_transcript",
    "_atomic_write_json",
    "_unlink_safe",
]
