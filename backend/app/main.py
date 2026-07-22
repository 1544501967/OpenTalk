"""FastAPI application entrypoint.

Phase 1.4 scope: full WebSocket session loop at ``/ws/session`` driven by
:class:`app.dispatcher.dispatcher.run_session`, with a backpressure WS
sender task and (P1.5) the real Judge task —
:func:`app.interruption.judge_task.judge_loop` wrapped in a one-shot
crash-restart (plan §5 P1.5).

Phase 1.6 scope (carried): ``GET /api/transcripts/{session_id}`` returns
the exported transcript; production view by default, debug view gated by
``OPEN_TALK_DEV=1``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, ValidationError

from app.agents.personas import (
    build_agents as registry_build_agents,
    default_config as registry_default_config,
    list_templates as registry_list_templates,
)
from app.config import InterruptConfig, load_app_config

from dotenv import load_dotenv
from app.dispatcher.dispatcher import (
    DEFAULT_JUDGE_TIMEOUT,
    DEFAULT_MAX_TURNS,
    JudgeCandidate,
    JudgeVerdict,
    run_session,
)
from app.dispatcher.ws_sender import (
    DEFAULT_OVERLOAD_TIMEOUT,
    DEFAULT_SEND_TIMEOUT,
    DEFAULT_WS_OUT_Q_MAXSIZE,
)
from app.interruption.judge_task import (
    POISON_CANDIDATE_ID,
    judge_loop,
)
from app.llm.client import reset_client_cache
from app.logging import (
    LOG_EVENT_RECONNECT,
    LOG_EVENT_SESSION_LIFECYCLE,
    configure_logging,
)
from app.transcript.accumulator import TranscriptAccumulator, WSEvent
from app.tts import synthesize_session
from app.tts.mimo_client import (
    MimoAuthError,
    MimoConfigError,
    MimoRequestError,
    MimoResponseError,
)
# Session-history store (SQLite) + history API router. Kept in a sibling
# package so main.py only registers the router here — all routes live in
# app/routers/sessions.py (CLAUDE.md file-length guard on main.py).
from app.routers import sessions as sessions_router
from app.storage.db import init_db, update_audio_path

# P3.3: configure structured JSON logging as soon as the app module loads
# so even import-time log records flow through our formatter. The env
# overrides (OPEN_TALK_LOG_LEVEL / OPEN_TALK_LOG_FORMAT) keep tests quiet
# by setting level=WARNING + format=text in conftest.
configure_logging()

logger = logging.getLogger("opentalk.main")

# P1.8: load .env into os.environ so llm.client.get_client() (OPENAI_API_KEY /
# OPENAI_BASE_URL) and llm_judge._judge_model() (JUDGE_MODEL) pick up runtime
# config without requiring a manual `source .env` before uvicorn.
load_dotenv()
_APP_CFG = load_app_config()

app = FastAPI(
    title="OpenTalk",
    description="Dual-agent emergent interview dialogue system.",
    version="0.1.0",
)

# Allow the Vite dev server (default http://localhost:5173) to call us from
# the browser during development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# History API (browse / search / detail / delete past sessions). All routes
# live in app/routers/sessions.py; main.py only registers the router here.
app.include_router(sessions_router.router)

# Ensure the SQLite history DB + sessions table exist before the first
# request. Idempotent; per-call schema insurance lives in storage.db._connect
# so correctness does not depend on this line, but creating the default
# data/opentalk.db up front avoids a first-write race.
init_db()

# Directory exporter writes into. Overridable via env for tests / deployments.
TRANSCRIPTS_DIR: Path = Path(os.environ.get("OPEN_TALK_TRANSCRIPTS_DIR", "transcripts"))

# Conservative session-id whitelist (blocks path traversal). Allow alnum +
# ``-`` + ``_``; reject anything that could escape the transcripts dir.
_SESSION_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


# ---------------------------------------------------------------------------
# P3.3 §4.3 reconnect: in-memory session registry
# ---------------------------------------------------------------------------
#
# When a client disconnects mid-session we keep the dispatcher + judge
# tasks alive for ``SESSION_GRACE_SECONDS`` (default 30s). If the client
# reconnects within that window with ``{type: "reconnect", session_id,
# last_event_seq}``, the route handler:
#
#   1. Looks up the live ``_SessionState``.
#   2. Replays every committed WSEvent with ``event_seq > last_event_seq``
#      to the new WS (synchronous ``send_json`` — bypasses ws_out_q).
#   3. Spawns a fresh sender task that drains ``ws_out_q`` for events the
#      dispatcher produces after the reconnect handshake.
#
# If no reconnect arrives within the grace window the cleanup task fires:
# stop_event is set so the dispatcher exits cleanly, then the registry
# entry is removed. MVP scope: single-process uvicorn (multi-worker
# deployments would split state across workers — explicitly out of scope
# per plan P3.3, requires Redis/external coordinator).

SESSION_GRACE_SECONDS: float = float(
    os.environ.get("OPEN_TALK_SESSION_GRACE_SECONDS", "30")
)


@dataclass
class _SessionState:
    """Live per-session state retained across WS reconnects.

    ``sender_lock`` serializes reconnect handshakes so two simultaneous
    reconnect attempts cannot both spawn a sender task. The lock is held
    only briefly (during replay + sender swap), never across user code.
    """

    session_id: str
    accumulator: TranscriptAccumulator
    stop_event: asyncio.Event
    ws_out_q: asyncio.Queue
    judge_in_q: asyncio.Queue
    judge_out_q: asyncio.Queue
    config: InterruptConfig
    dispatcher_task: Optional[asyncio.Task] = None
    judge_task: Optional[asyncio.Task] = None
    sender_task: Optional[asyncio.Task] = None
    # Mutable slot the sender reads on each iteration; the reconnect
    # handler points it at the new WebSocket.
    current_ws: Optional[WebSocket] = None
    last_active_at: float = field(default_factory=time.monotonic)
    cleanup_task: Optional[asyncio.Task] = None
    sender_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# module-level registry: ``{session_id: _SessionState}``. Single-process
# only — see module docstring.
_SESSION_REGISTRY: dict[str, _SessionState] = {}


def register_session(state: _SessionState) -> None:
    """Insert ``state`` into the registry. Idempotent on session_id."""
    _SESSION_REGISTRY[state.session_id] = state
    logger.info(
        "session registered",
        extra={
            "event": LOG_EVENT_SESSION_LIFECYCLE,
            "session_id": state.session_id,
        },
    )


def unregister_session(session_id: str) -> Optional[_SessionState]:
    """Pop and return the session state, or ``None`` if not present."""
    state = _SESSION_REGISTRY.pop(session_id, None)
    if state is not None:
        logger.info(
            "session unregistered",
            extra={
                "event": LOG_EVENT_SESSION_LIFECYCLE,
                "session_id": session_id,
            },
        )
    return state


def get_session(session_id: str) -> Optional[_SessionState]:
    """Look up a live session by id (None if unknown / expired)."""
    return _SESSION_REGISTRY.get(session_id)


async def _cancel_task(task: Optional[asyncio.Task], *, timeout: float = 5.0) -> None:
    """Best-effort cancel + wait. Never raises."""
    if task is None or task.done():
        return
    try:
        task.cancel()
    except Exception:
        return
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _session_cleanup_later(session_id: str, grace: float) -> None:
    """Coroutine scheduled when a client disconnects mid-session.

    Sleeps ``grace`` seconds; if no reconnect arrives in that window the
    session state is torn down (stop_event set, dispatcher/judge/sender
    tasks awaited, registry entry removed). Cancelled by the reconnect
    handler when a new WS attaches before the deadline.
    """
    try:
        await asyncio.sleep(grace)
    except asyncio.CancelledError:
        return
    state = _SESSION_REGISTRY.get(session_id)
    if state is None:
        return
    logger.info(
        "session grace window expired; tearing down",
        extra={
            "event": LOG_EVENT_SESSION_LIFECYCLE,
            "session_id": session_id,
            "grace_seconds": grace,
        },
    )
    state.stop_event.set()
    # Wake the judge loop so it observes the poison sentinel cleanly.
    try:
        state.judge_in_q.put_nowait(
            JudgeCandidate(
                candidate_id=POISON_CANDIDATE_ID,
                session_id=session_id,
                speaker="",
                segment_text="",
                segment_order=-1,
                message_id="",
                is_candidate_point=False,
                config_version=0,
            )
        )
    except Exception:
        pass
    await _cancel_task(state.dispatcher_task)
    await _cancel_task(state.judge_task)
    await _cancel_task(state.sender_task)
    unregister_session(session_id)


async def _resilient_sender_loop(
    state: _SessionState,
    *,
    send_timeout: float = DEFAULT_SEND_TIMEOUT,
) -> None:
    """Drain ``ws_out_q`` and push events to ``state.current_ws``.

    P3.3 §4.3 reconnect: the sender reads ``state.current_ws`` on every
    iteration. When the WS disconnects (the route handler sets
    ``current_ws = None``) the sender drains and discards events — they
    remain in the accumulator's ``_event_log`` and are replayed on the
    next reconnect.

    On a ``send_json`` failure the sender marks ``current_ws = None`` so
    subsequent events drop until a new WS attaches. This avoids the
    backpressure cascade that would otherwise shut down the dispatcher
    while the client is briefly disconnected.

    Shutdown: the dispatcher enqueues a ``None`` sentinel via
    ``ws_out_q.put_nowait(None)`` (see ``_finalize_and_export``); the
    sender drains any lingering events synchronously and exits.
    """
    q = state.ws_out_q
    while True:
        event = await q.get()
        if event is None:
            # Sentinel: drain synchronously, then exit.
            while not q.empty():
                tail = q.get_nowait()
                if tail is None:
                    continue
                ws = state.current_ws
                if ws is None:
                    continue
                try:
                    payload = tail.to_dict()
                    await asyncio.wait_for(
                        ws.send_json(payload), timeout=send_timeout
                    )
                except Exception as exc:
                    logger.debug(
                        "resilient sender drain send failed: %s", exc
                    )
                    state.current_ws = None
            return

        ws = state.current_ws
        if ws is None:
            # No client attached — drop. Event is preserved in the
            # accumulator's event_log and will be replayed on reconnect.
            continue

        try:
            payload = event.to_dict()
        except Exception as exc:
            logger.error("WSEvent.to_dict failed; dropping: %s", exc)
            continue

        try:
            await asyncio.wait_for(ws.send_json(payload), timeout=send_timeout)
        except Exception as exc:
            # WS went away (client disconnected, network blip). Mark the
            # slot as None so we drain until a reconnect arrives. The
            # route handler's onclose arm schedules cleanup; we don't
            # trigger it from here.
            logger.debug("resilient sender send failed: %s", exc)
            state.current_ws = None


async def _replay_events_to_ws(
    state: _SessionState, ws: WebSocket, last_event_seq: int
) -> int:
    """Send every committed event with ``seq > last_event_seq`` to ``ws``.

    Returns the highest ``event_seq`` actually sent (or ``last_event_seq``
    if nothing was replayed) so the caller can arm the sender with a
    dedup threshold.

    Sends happen synchronously (``await ws.send_json``) and *outside*
    ``ws_out_q`` so they cannot interleave with the sender task's
    post-reconnect deliveries. After replay the sender task takes over
    for live events.
    """
    events = state.accumulator.replay_events_since(last_event_seq)
    max_sent = last_event_seq
    for evt in events:
        try:
            payload = evt.to_dict()
            await ws.send_json(payload)
        except Exception as exc:
            logger.warning(
                "replay send failed at seq=%s: %s",
                getattr(evt, "event_seq", "?"),
                exc,
            )
            break
        seq = getattr(evt, "event_seq", None)
        if seq is not None and seq > max_sent:
            max_sent = seq
    logger.info(
        "session replayed events to reconnecting client",
        extra={
            "event": LOG_EVENT_RECONNECT,
            "session_id": state.session_id,
            "replayed_count": len(events),
            "last_event_seq": last_event_seq,
            "max_sent": max_sent,
        },
    )
    return max_sent


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Template library (P3.1)
# ---------------------------------------------------------------------------


@app.get("/api/templates")
async def list_templates() -> dict:
    """Return the available persona templates (plan §3 / P3.1).

    Response shape::

        {"templates": [{"id": str, "name": str, "description": str}, ...]}

    Order matches the registry order in
    :mod:`app.agents.personas` (host_guest first for backward compat).
    """
    return {"templates": registry_list_templates()}


# ---------------------------------------------------------------------------
# Provider configuration REST API (P2): frontend-configured model provider
# ---------------------------------------------------------------------------

# The four .env keys managed by the provider-config API. Anything else in .env
# (comments, unrelated keys) is preserved verbatim across atomic rewrites.
_PROVIDER_ENV_KEYS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MAIN_MODEL",
    "JUDGE_MODEL",
)


def _resolve_env_path() -> Path:
    """Return the absolute path of the ``.env`` the app loaded at startup.

    Mirrors ``pydantic-settings``' default (cwd-relative ``.env``) and exposes
    an override (``OPENTALK_ENV_PATH``) for tests so they never touch the real
    ``backend/.env``.
    """
    override = os.environ.get("OPENTALK_ENV_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return Path.cwd() / ".env"


def _parse_env_text(text: str) -> list[tuple[str, str, str]]:
    """Split ``.env`` text into ``(key, value, raw_line)`` triples.

    Preserves comment / blank lines by emitting ``("", "", raw_line)`` for
    them so the writer can reproduce the file byte-for-byte except for the
    keys being updated.

    A line is treated as a key assignment iff it matches ``^KEY=VALUE$``
    where KEY is ``[A-Za-z_][A-Za-z0-9_]*``. Surrounding whitespace around
    value is stripped; surrounding quotes are kept (we don't reinterpret
    them — we always write unquoted values, which is consistent with the
    existing hand-written ``backend/.env``).
    """
    parsed: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            parsed.append(("", "", raw))
            continue
        if "=" not in raw:
            parsed.append(("", "", raw))
            continue
        head, _, tail = raw.partition("=")
        key = head.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            parsed.append(("", "", raw))
            continue
        # Strip a single pair of surrounding quotes (single or double) if present.
        value = tail.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed.append((key, value, raw))
    return parsed


def _render_env_lines(parsed: list[tuple[str, str, str]]) -> list[str]:
    """Reconstruct .env lines from the parsed structure (no trailing newline)."""
    out: list[str] = []
    for key, value, raw in parsed:
        if key:
            out.append(f"{key}={value}")
        else:
            out.append(raw)
    return out


def _atomic_write_env(path: Path, updates: dict[str, Optional[str]]) -> dict[str, bool]:
    """Atomically rewrite ``path`` applying ``updates``.

    * ``updates[key] = "value"`` sets the key (inserted at end if absent).
    * ``updates[key] = None`` means "leave existing value untouched".

    Returns a dict mapping each updated key to whether it is now present
    in the file (used to report ``key_set`` to the caller). Other lines
    (comments, unrelated keys, blank lines) are preserved verbatim.

    Writes to a temp file in the same directory then ``os.replace`` swaps
    it into place — atomic on POSIX so a crash mid-write never leaves a
    half-edited ``.env``.
    """
    if path.exists():
        original = path.read_text(encoding="utf-8")
        parsed = _parse_env_text(original)
    else:
        parsed = []

    # Apply in-place updates for existing keys; track which ones we still need
    # to append.
    still_to_set: dict[str, str] = {k: v for k, v in updates.items() if v is not None}
    new_parsed: list[tuple[str, str, str]] = []
    for key, value, raw in parsed:
        if key in still_to_set:
            new_parsed.append((key, still_to_set[key], f"{key}={still_to_set[key]}"))
            del still_to_set[key]
        else:
            new_parsed.append((key, value, raw))

    # Append any keys that weren't already present.
    needs_leading_blank = bool(new_parsed) and new_parsed[-1][2].strip() != ""
    for key, value in still_to_set.items():
        if needs_leading_blank:
            new_parsed.append(("", "", ""))
            needs_leading_blank = False
        line = f"{key}={value}"
        new_parsed.append((key, value, line))

    rendered = "\n".join(_render_env_lines(new_parsed))
    if not rendered.endswith("\n"):
        rendered += "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.replace(tmp_name, path)
    except Exception:
        # Best-effort cleanup of the temp file on failure path.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    # Report presence for every key the caller asked about (incl. "leave alone").
    present: dict[str, bool] = {}
    final_keys = {k for k, _, _ in new_parsed if k}
    for k, v in updates.items():
        if v is not None:
            present[k] = bool(v)
        else:
            present[k] = k in final_keys and any(
                kk == k and vv for kk, vv, _ in new_parsed
            )
    return present


class ProviderUpdate(BaseModel):
    """Front-end payload for ``POST /api/provider``.

    ``api_key`` is optional: an empty / None value means "leave the existing
    key untouched" so users can change model / base_url without re-entering
    the secret. The endpoint never returns the key itself.
    """

    provider: str
    api_key: str = ""
    base_url: str = ""
    main_model: str = ""
    judge_model: str = ""


@app.get("/api/provider")
async def get_provider() -> dict:
    """Return current provider config for front-end form init.

    Never returns the API key value — only ``key_set`` (whether the .env
    currently has a non-empty ``OPENAI_API_KEY``).
    """
    env_path = _resolve_env_path()
    key_set = False
    base_url = ""
    main_model = ""
    judge_model = ""
    if env_path.is_file():
        parsed = _parse_env_text(env_path.read_text(encoding="utf-8"))
        lookup = {k: v for k, v, _ in parsed if k}
        key_set = bool(lookup.get("OPENAI_API_KEY"))
        base_url = lookup.get("OPENAI_BASE_URL", "") or ""
        main_model = lookup.get("MAIN_MODEL", "") or ""
        judge_model = lookup.get("JUDGE_MODEL", "") or ""
    # Fall back to the in-memory AppConfig if .env missing / partial.
    if not main_model:
        main_model = _APP_CFG.main_model
    if not judge_model:
        judge_model = _APP_CFG.judge_model
    if not base_url:
        base_url = _APP_CFG.openai_base_url or ""
    return {
        "base_url": base_url,
        "main_model": main_model,
        "judge_model": judge_model,
        "key_set": key_set,
    }


@app.post("/api/provider")
async def update_provider(payload: ProviderUpdate) -> dict:
    """Update the model provider by atomically rewriting ``.env``.

    See module docstring & :class:`ProviderUpdate` for field semantics. After
    the write we reload env vars, refresh ``_APP_CFG``, and clear the LLM
    client singleton so subsequent calls pick up the new credentials.
    """
    env_path = _resolve_env_path()

    updates: dict[str, Optional[str]] = {
        # Empty / whitespace-only api_key means "leave the existing key alone".
        "OPENAI_API_KEY": payload.api_key.strip() or None,
        "OPENAI_BASE_URL": payload.base_url.strip() or "",
        "MAIN_MODEL": payload.main_model.strip() or "",
        "JUDGE_MODEL": payload.judge_model.strip() or "",
    }

    try:
        present = _atomic_write_env(env_path, updates)
    except OSError as exc:
        logger.error("failed to rewrite .env at %s: %s", env_path, exc)
        raise HTTPException(status_code=500, detail=f"failed to write .env: {exc}") from exc

    # Reload env + AppConfig + LLM client cache so the new values take effect.
    # ``override=True`` ensures values from .env win over any stale os.environ.
    load_dotenv(env_path, override=True)
    global _APP_CFG
    _APP_CFG = load_app_config()
    reset_client_cache()

    return {
        "ok": True,
        "provider": payload.provider,
        "base_url": payload.base_url.strip(),
        "main_model": payload.main_model.strip(),
        "judge_model": payload.judge_model.strip(),
        "key_set": present.get("OPENAI_API_KEY", False),
    }


@app.get("/api/transcripts/{session_id}")
async def get_transcript(session_id: str, debug: int = 0) -> dict:
    """Return the exported transcript for ``session_id``.

    * Default: production view (``transcripts/{session_id}.json``).
    * ``?debug=1``: debug view (``transcripts/{session_id}.debug.json``),
      gated behind ``OPEN_TALK_DEV=1`` so production deployments cannot
      leak ``judge_raw_output`` etc. (plan §4.4.1).
    """
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")

    want_debug = bool(debug)
    if want_debug and os.environ.get("OPEN_TALK_DEV") != "1":
        raise HTTPException(
            status_code=403,
            detail="debug view disabled (set OPEN_TALK_DEV=1 to enable)",
        )

    suffix = ".debug.json" if want_debug else ".json"
    path = TRANSCRIPTS_DIR / f"{session_id}{suffix}"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="transcript not found")
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        logger.error("corrupt transcript at %s: %s", path, exc)
        raise HTTPException(status_code=500, detail="corrupt transcript") from exc


# ---------------------------------------------------------------------------
# TTS download MVP (plan §4 / Revision 2 R2): async job API
# ---------------------------------------------------------------------------
#
# ``POST /api/tts/{session_id}`` kicks off a background synthesis job and
# returns ``{job_id}`` immediately (202). Synthesizing a full session is
# slow (one MiMo call per segment) and the pydub mix is CPU-bound, so a
# synchronous handler would (a) blow past reverse-proxy 60s timeouts and
# (b) block the event loop (starving /health). The job pattern fixes both.
#
# State lives in the module-level ``_TTS_JOBS`` registry, mirroring the
# ``_SESSION_REGISTRY`` reconnect pattern. Like that registry it is
# single-process uvicorn only (multi-worker needs Redis — Phase 2).
#
# Lifecycle: pending → done|failed → (TTL evict after TTS_JOB_TTL_SECONDS).
# Each ``TTSJobState`` holds a strong reference to its background ``task``
# (asyncio GCs fire-and-forget tasks otherwise — see _SessionState.sender_task).

TTS_JOB_TTL_SECONDS: float = float(
    os.environ.get("OPEN_TALK_TTS_JOB_TTL_SECONDS", "600")
)
# Silence-fallback ratio above which the job surfaces a ``high_silence_ratio``
# warning so the front-end can flag a degraded render (R6).
HIGH_SILENCE_RATIO: float = 0.3


@dataclass
class TTSJobState:
    """One TTS synthesis job's mutable state."""

    job_id: str
    session_id: str
    status: str = "pending"  # pending | done | failed
    audio_path: Optional[Path] = None
    fallback_count: int = 0
    total_segments: int = 0
    warnings: list[str] = field(default_factory=list)
    error: Optional[str] = None
    error_code: Optional[str] = None  # auth | upstream | config | internal
    created_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    task: Optional[asyncio.Task] = None  # strong ref — anti-GC
    cleanup_task: Optional[asyncio.Task] = None


# module-level registry: ``{job_id: TTSJobState}``. Single-process only.
_TTS_JOBS: dict[str, TTSJobState] = {}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically (tempfile + ``os.replace``).

    Same POSIX-atomic pattern as :func:`_atomic_write_env` so a crash mid-write
    never leaves a half-written ``.tts.wav`` that the download route would
    then stream to the client.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


async def _run_tts_job(job_id: str, transcript: dict) -> None:
    """Background synthesis + mix for one job; updates ``_TTS_JOBS[job_id]``.

    Error mapping (consumed by the poll endpoint / front-end):

    * :class:`MimoAuthError` / 401 → ``error_code=auth``
    * :class:`MimoRequestError` / :class:`MimoResponseError` → ``upstream``
    * :class:`MimoConfigError` (missing key) → ``config``
    * anything else → ``internal``

    Never raises — failures are recorded on the job state so the poll endpoint
    can report them.
    """
    state = _TTS_JOBS.get(job_id)
    if state is None:  # pragma: noCover - defensive (evicted mid-flight)
        return
    try:
        wav, report = await synthesize_session(transcript)
        out_path = TRANSCRIPTS_DIR / f"{state.session_id}.tts.wav"
        _atomic_write_bytes(out_path, wav)

        warnings: list[str] = []
        if report.total_segments > 0:
            ratio = report.fallback_count / report.total_segments
            if ratio > HIGH_SILENCE_RATIO:
                warnings.append("high_silence_ratio")

        state.audio_path = out_path
        state.fallback_count = report.fallback_count
        state.total_segments = report.total_segments
        state.warnings = warnings
        state.status = "done"
        logger.info(
            "tts job done: job=%s session=%s segments=%d fallback=%d",
            job_id,
            state.session_id,
            report.total_segments,
            report.fallback_count,
        )
        # Persist the wav path onto the session-history row so the history
        # API can stream it later. Best-effort: TTS may run before the
        # session row exists (e.g. legacy transcript) — update returns
        # False silently in that case. sqlite write runs off the loop.
        try:
            updated = await asyncio.to_thread(
                update_audio_path,
                state.session_id,
                str(out_path),
                report.fallback_count,
            )
            if not updated:
                logger.debug(
                    "history row missing for session=%s; audio_path not saved",
                    state.session_id,
                )
        except Exception as exc:  # pragma: no cover - history must never break TTS
            logger.warning("could not update history audio_path: %s", exc)
    except MimoAuthError as exc:
        state.status = "failed"
        state.error_code = "auth"
        state.error = "MiMo auth failed"
        logger.warning("tts job auth failure: job=%s: %s", job_id, exc)
    except (MimoRequestError, MimoResponseError) as exc:
        state.status = "failed"
        state.error_code = "upstream"
        state.error = "MiMo upstream error"
        logger.warning("tts job upstream failure: job=%s: %s", job_id, exc)
    except MimoConfigError as exc:
        state.status = "failed"
        state.error_code = "config"
        state.error = str(exc)
        logger.error("tts job config failure: job=%s: %s", job_id, exc)
    except Exception as exc:
        state.status = "failed"
        state.error_code = "internal"
        state.error = str(exc)
        logger.exception("tts job internal failure: job=%s", job_id)
    finally:
        state.finished_at = time.monotonic()
        # Evict after TTL so a long-running instance doesn't leak finished jobs.
        state.cleanup_task = asyncio.create_task(
            _tts_job_cleanup_later(job_id, TTS_JOB_TTL_SECONDS),
            name=f"tts_cleanup[{job_id}]",
        )


async def _tts_job_cleanup_later(job_id: str, ttl: float) -> None:
    """Evict a finished job from ``_TTS_JOBS`` after ``ttl`` seconds.

    Gives the front-end a window to poll the final status before the entry is
    dropped. Cancelled implicitly when the process exits.
    """
    try:
        await asyncio.sleep(ttl)
    except asyncio.CancelledError:
        return
    _TTS_JOBS.pop(job_id, None)


@app.post("/api/tts/{session_id}", status_code=202)
async def start_tts(session_id: str) -> dict:
    """Kick off a background TTS job for ``session_id``; return ``{job_id}``.

    * 400 — invalid ``session_id`` (fails the whitelist).
    * 404 — no production transcript on disk.
    * 202 — job accepted; poll ``GET /api/tts/jobs/{job_id}``.
    """
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")
    transcript_path = TRANSCRIPTS_DIR / f"{session_id}.json"
    if not transcript_path.is_file():
        raise HTTPException(status_code=404, detail="transcript not found")
    try:
        with transcript_path.open("r", encoding="utf-8") as f:
            transcript = json.load(f)
    except json.JSONDecodeError as exc:
        logger.error("corrupt transcript at %s: %s", transcript_path, exc)
        raise HTTPException(status_code=500, detail="corrupt transcript") from exc

    import uuid as _uuid

    job_id = _uuid.uuid4().hex
    state = TTSJobState(job_id=job_id, session_id=session_id)
    _TTS_JOBS[job_id] = state
    task = asyncio.create_task(
        _run_tts_job(job_id, transcript),
        name=f"tts[{job_id}]",
    )
    # Hold a strong reference so asyncio doesn't GC the task mid-flight.
    state.task = task
    logger.info(
        "tts job accepted: job=%s session=%s",
        job_id,
        session_id,
        extra={"event": LOG_EVENT_SESSION_LIFECYCLE, "session_id": session_id},
    )
    return {"job_id": job_id, "status": "pending"}


@app.get("/api/tts/jobs/{job_id}")
async def get_tts_job(job_id: str) -> dict:
    """Poll a TTS job.

    * pending → ``{"status": "pending"}``
    * done → ``{"status": "done", "audio_url": ..., "fallback_count": ...,
      "total_segments": ..., "warnings": [...]}``
    * failed → ``{"status": "failed", "error": ..., "error_code": ...}``
    * unknown / evicted job_id → 404.
    """
    state = _TTS_JOBS.get(job_id)
    if state is None:
        raise HTTPException(status_code=404, detail="tts job not found")
    resp: dict = {
        "job_id": job_id,
        "status": state.status,
        "session_id": state.session_id,
    }
    if state.status == "done":
        resp["audio_url"] = f"/api/tts/{state.session_id}/download"
        resp["fallback_count"] = state.fallback_count
        resp["total_segments"] = state.total_segments
        resp["warnings"] = list(state.warnings)
    elif state.status == "failed":
        resp["error"] = state.error
        resp["error_code"] = state.error_code
    return resp


@app.get("/api/tts/{session_id}/download")
async def download_tts(session_id: str) -> FileResponse:
    """Stream the synthesized wav for ``session_id``.

    * 400 — invalid ``session_id``.
    * 404 — no rendered wav on disk yet (job not done, or never run).
    """
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")
    path = TRANSCRIPTS_DIR / f"{session_id}.tts.wav"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="tts audio not found")
    return FileResponse(
        str(path),
        media_type="audio/wav",
        filename=f"{session_id}.tts.wav",
    )


# ---------------------------------------------------------------------------
# Judge task wiring (P1.5 real judge_loop + one-shot crash-restart)
# ---------------------------------------------------------------------------


async def _run_judge_with_restart(
    judge_in_q: asyncio.Queue,
    judge_out_q: asyncio.Queue,
    *,
    agent_registry: dict,
    topic: str,
    config: InterruptConfig,
    stop_event: asyncio.Event,
    llm_stream_fn=None,
    max_attempts: int = 2,
) -> None:
    """Run :func:`judge_loop` with one-shot crash-restart (plan §5 P1.5).

    Lifecycle:

    * Initial attempt — call :func:`judge_loop`. Returns cleanly on
      poison sentinel.
    * On exception — restart **once** after a brief backoff. The
      second crash gives up: log at ERROR level and exit. The
      Dispatcher's per-candidate ``wait_for(judge_out_q.get(),
      timeout=judge_timeout)`` will then time out and fall back to
      "don't interrupt", so the session can still wind down gracefully.

    ``asyncio.CancelledError`` is re-raised so the caller (route
    handler) can tear the session down on disconnect.

    Kept here (not in ``judge_task.py``) because the restart policy is a
    route-level concern — it has to coordinate with the dispatcher /
    sender tasks and the stop_event.
    """
    attempts = 0
    while attempts < max_attempts:
        try:
            await judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=agent_registry,
                topic=topic,
                config=config,
                llm_stream_fn=llm_stream_fn,
            )
            return  # clean exit via poison sentinel
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts += 1
            if attempts >= max_attempts:
                logger.error(
                    "judge_loop crashed %d times; giving up (last error: %s)",
                    attempts,
                    exc,
                )
                return
            logger.warning(
                "judge_loop crashed (attempt %d/%d); restarting: %s",
                attempts,
                max_attempts,
                exc,
            )
            # Brief backoff so a transient error (e.g. env hiccup) clears.
            # Keep it short — the Dispatcher is waiting on verdicts.
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.25)
                # stop_event fired during backoff — give up cleanly.
                return
            except asyncio.TimeoutError:
                continue


# ---------------------------------------------------------------------------
# WebSocket session route
# ---------------------------------------------------------------------------


def _apply_config_update(config: InterruptConfig, updates: object) -> int:
    """Merge a hot ``update_config`` payload into the live session config.

    Plan P2.1 semantics:

    * Top-level fields on :class:`InterruptConfig` are replaced verbatim
      from ``updates`` (``candidate_rules`` replaces the dict; we do
      **not** deep-merge individual rule switches — the front-end always
      sends the full rules dict).
    * The ``version`` field is **not** taken from the payload — it is
      monotonically bumped by 1 here so the back-end stays the source of
      truth for config-version provenance (each segment records the
      ``config.version`` that was active when it was emitted).
    * Unknown keys are silently ignored so a front-end sending extra
      debug fields doesn't break the session.
    * Invalid values (wrong type / out of range) are skipped without
      aborting the whole update. Pydantic v2 does not validate on
      ``setattr`` by default, so we validate each field via a throwaway
      model construction and only propagate values that pass.

    Returns the new ``config.version`` after the bump.

    The mutation is **mutating in place** — both the dispatcher and the
    judge task hold the same config reference and pick up the new field
    values on their next read. Judge snapshots via
    :meth:`InterruptConfig.model_copy` (plan P2.1) ensure any in-flight
    candidate evaluation is unaffected.
    """
    if not isinstance(updates, dict):
        return config.version
    model_cls = type(config)
    for key, value in updates.items():
        if key == "version":
            # Server-owned; never accepted from client.
            continue
        if not hasattr(config, key):
            continue
        # Validate the single field by constructing a throwaway instance
        # with just that field overridden. On ValidationError we skip the
        # field but keep processing the rest of the payload.
        try:
            validated = model_cls.model_validate({key: value})
        except (ValidationError, TypeError, ValueError) as exc:
            logger.warning(
                "update_config: ignoring invalid value for %s=%r: %s",
                key,
                value,
                exc,
            )
            continue
        try:
            setattr(config, key, getattr(validated, key))
        except (ValidationError, TypeError, ValueError) as exc:
            logger.warning(
                "update_config: setattr rejected for %s=%r: %s",
                key,
                value,
                exc,
            )
    config.version = config.version + 1
    return config.version


@app.websocket("/ws/session")
async def ws_session(ws: WebSocket) -> None:
    """Full session loop (plan §5 P1.4) with P3.3 reconnect support.

    Protocol (plan §4.3 + P3.3 reconnect):

    * client → server: ``{"type": "start_session", "topic": "...",
      "template": "host_guest", "config": {...}}`` then optionally
      ``{"type": "stop_session"}``.
    * client → server (reconnect): ``{"type": "reconnect", "session_id":
      "...", "last_event_seq": N}`` — replays every committed event with
      ``seq > N`` to this fresh WS and re-attaches the sender to the
      still-running dispatcher / judge tasks.
    * server → client: ``session_started`` / ``turn_started`` / ``sentence``
      / ``interruption`` / ``turn_ended`` / ``session_ended`` / ``error`` /
      ``warning``.

    Wiring (new session):

    1. Accept the WS, await ``start_session``.
    2. Build the agent pair + accumulator + three queues (``ws_out_q``,
       ``judge_in_q``, ``judge_out_q``) and the :class:`_SessionState`.
    3. Start the resilient sender task (drains ``ws_out_q`` →
       ``ws.send_json``, drops when no client attached), the judge task,
       and the dispatcher task.
    4. Run an inbound-pump loop so the client can send ``stop_session`` /
       ``update_config``.
    5. On ``WebSocketDisconnect`` mark the WS slot empty and schedule a
       30s cleanup; the dispatcher + judge keep running so the client
       can reconnect and replay missed events.

    Wiring (reconnect):

    1. Look up the live ``_SessionState`` by ``session_id``. If missing /
       expired, emit ``error{code: ws_protocol_error}`` and close.
    2. Cancel any prior sender task and drain ``ws_out_q`` (those events
       are already in the accumulator's ``_event_log`` and will be
       replayed).
    3. Replay every committed event with ``seq > last_event_seq`` directly
       to the new WS.
    4. Spawn a fresh resilient sender pointing at the new WS.
    5. Cancel the pending cleanup task so the grace window resets.
    """
    await ws.accept()

    # ----- 1. wait for first frame (start_session OR reconnect) -----
    try:
        first = await ws.receive_text()
    except WebSocketDisconnect:
        logger.info("client disconnected before first frame")
        return

    try:
        payload = json.loads(first)
    except json.JSONDecodeError:
        await _send_error(ws, code="ws_protocol_error", message="invalid JSON start frame")
        return

    if not isinstance(payload, dict):
        await _send_error(ws, code="ws_protocol_error", message="expected JSON object frame")
        return

    frame_type = payload.get("type")
    if frame_type == "reconnect":
        await _run_reconnect_flow(ws, payload)
        return
    if frame_type != "start_session":
        await _send_error(
            ws,
            code="ws_protocol_error",
            message="expected start_session or reconnect frame",
        )
        return

    await _run_new_session_flow(ws, payload)


async def _run_new_session_flow(ws: WebSocket, payload: dict) -> None:
    """Spin up a fresh dispatcher + judge + resilient sender, then pump."""
    topic = str(payload.get("topic", "")).strip()
    template = str(payload.get("template", "host_guest"))
    if not topic:
        await _send_error(ws, code="ws_protocol_error", message="start_session.topic is required")
        return

    # P3.1: build the live InterruptConfig from the template's default as
    # base, then merge any client-supplied ``config`` overrides on top.
    # Unknown template → registry raises ValueError → ws_protocol_error.
    try:
        base_config = registry_default_config(template)
    except ValueError as exc:
        await _send_error(ws, code="ws_protocol_error", message=str(exc))
        return

    client_overrides = payload.get("config") or {}
    if not isinstance(client_overrides, dict):
        client_overrides = {}
    # ``version`` is server-owned; never accept it from the client.
    client_overrides = {k: v for k, v in client_overrides.items() if k != "version"}
    merged_fields = base_config.model_dump()
    merged_fields.update(client_overrides)
    try:
        config = InterruptConfig(**merged_fields)
    except (ValidationError, TypeError) as exc:
        await _send_error(
            ws,
            code="ws_protocol_error",
            message=f"invalid config: {exc}",
        )
        return

    # Optional max_turns override (frontend-configurable session length).
    # Falls back to DEFAULT_MAX_TURNS when absent/invalid.
    try:
        max_turns = int(payload.get("max_turns") or DEFAULT_MAX_TURNS)
        if max_turns < 1:
            max_turns = DEFAULT_MAX_TURNS
    except (TypeError, ValueError):
        max_turns = DEFAULT_MAX_TURNS

    # ----- build agents / accumulator / queues -----
    try:
        agent_a, agent_b = registry_build_agents(template=template, topic=topic)
    except ValueError as exc:
        await _send_error(ws, code="ws_protocol_error", message=str(exc))
        return
    # P1.8: wire MAIN_MODEL from AppConfig into both agents (build_agents has
    # no model arg; without this the Agent default gpt-4.1-mini hits non-OpenAI
    # endpoints with "model not found").
    agent_a.main_model = _APP_CFG.main_model
    agent_b.main_model = _APP_CFG.main_model

    accumulator = TranscriptAccumulator()
    ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=DEFAULT_WS_OUT_Q_MAXSIZE)
    judge_in_q: asyncio.Queue = asyncio.Queue()
    judge_out_q: asyncio.Queue = asyncio.Queue()
    stop_event = asyncio.Event()

    # P3.3: the dispatcher will assign a session_id via the accumulator
    # during ``start_session``. We mint one up front here so the registry
    # key matches what the client receives in ``session_started``.
    session_id = (payload.get("session_id") or "").strip()
    if not session_id or not _SESSION_ID_RE.match(session_id):
        # Generate a fresh filesystem-safe id; client should adopt this
        # value from the ``session_started`` event for future reconnects.
        import uuid as _uuid

        session_id = _uuid.uuid4().hex

    # Judge task needs the interrupter's persona + interrupt_tendency for
    # the LLM prompt (plan §4.5). Index both speakers by id.
    agent_registry: dict = {agent_a.id: agent_a, agent_b.id: agent_b}

    state = _SessionState(
        session_id=session_id,
        accumulator=accumulator,
        stop_event=stop_event,
        ws_out_q=ws_out_q,
        judge_in_q=judge_in_q,
        judge_out_q=judge_out_q,
        config=config,
        current_ws=ws,
    )
    register_session(state)

    # ----- start helper tasks (resilient sender + judge + dispatcher) -----
    state.sender_task = asyncio.create_task(
        _resilient_sender_loop(state),
        name=f"ws_sender[{session_id}]",
    )
    state.judge_task = asyncio.create_task(
        _run_judge_with_restart(
            judge_in_q,
            judge_out_q,
            agent_registry=agent_registry,
            topic=topic,
            config=config,
            stop_event=stop_event,
        ),
        name=f"judge[{session_id}]",
    )
    state.dispatcher_task = asyncio.create_task(
        run_session(
            ws=ws,
            ws_out_q=ws_out_q,
            accumulator=accumulator,
            agents=[agent_a, agent_b],
            topic=topic,
            template=template,
            config=config,
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            session_id=session_id,
            out_dir=TRANSCRIPTS_DIR,
            max_turns=max_turns,
            judge_timeout=DEFAULT_JUDGE_TIMEOUT,
            overload_timeout=DEFAULT_OVERLOAD_TIMEOUT,
            stop_event=stop_event,
        ),
        name=f"dispatcher[{session_id}]",
    )

    try:
        await _inbound_pump(state, ws)
    finally:
        # Client is gone (or stop_session fired). Detach the WS so the
        # resilient sender stops pushing into the dead socket; schedule
        # the grace cleanup. The finally runs in the original route task;
        # we MUST NOT await the dispatcher here or we'd block the response.
        state.current_ws = None
        if state.cleanup_task is None or state.cleanup_task.done():
            state.cleanup_task = asyncio.create_task(
                _session_cleanup_later(session_id, SESSION_GRACE_SECONDS),
                name=f"cleanup[{session_id}]",
            )


async def _run_reconnect_flow(ws: WebSocket, payload: dict) -> None:
    """Handle a ``reconnect`` frame: replay + re-attach sender."""
    session_id = str(payload.get("session_id", "")).strip()
    if not session_id or not _SESSION_ID_RE.match(session_id):
        await _send_error(
            ws,
            code="ws_protocol_error",
            message="reconnect.session_id is required and must be filesystem-safe",
        )
        return

    state = get_session(session_id)
    if state is None:
        await _send_error(
            ws,
            code="ws_protocol_error",
            message=(
                f"session {session_id} not found (expired or never started); "
                "start a new session instead"
            ),
        )
        return

    # ``last_event_seq`` is the highest event_seq the client has already
    # received (``-1`` if the client saw nothing). Default to -1 for
    # backward compat with clients that omit the field.
    raw_seq = payload.get("last_event_seq", -1)
    try:
        last_event_seq = int(raw_seq)
    except (TypeError, ValueError):
        last_event_seq = -1

    # Stop the grace-window cleanup — the client is back.
    if state.cleanup_task is not None and not state.cleanup_task.done():
        state.cleanup_task.cancel()
        try:
            await state.cleanup_task
        except (asyncio.CancelledError, Exception):
            pass
        state.cleanup_task = None

    # Serialize against a concurrent reconnect attempt.
    async with state.sender_lock:
        # Cancel the prior sender (it's bound to the dead WS).
        await _cancel_task(state.sender_task)
        # Drain any pending events the dispatcher already enqueued; they
        # are in the accumulator's event_log and will be replayed below.
        while not state.ws_out_q.empty():
            try:
                state.ws_out_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        # Replay missing events to the new WS, *before* arming the sender
        # so we cannot race with new deliveries.
        try:
            await _replay_events_to_ws(state, ws, last_event_seq)
        except Exception as exc:
            logger.warning(
                "replay handshake raised; aborting reconnect: %s", exc
            )
            await _send_error(
                ws,
                code="ws_protocol_error",
                message=f"replay failed: {exc}",
            )
            return
        # Attach the new WS + start a fresh sender.
        state.current_ws = ws
        state.last_active_at = time.monotonic()
        state.sender_task = asyncio.create_task(
            _resilient_sender_loop(state),
            name=f"ws_sender[reconnect:{session_id}]",
        )

    # Hand off to the inbound pump for the new WS.
    try:
        await _inbound_pump(state, ws)
    finally:
        state.current_ws = None
        if state.cleanup_task is None or state.cleanup_task.done():
            state.cleanup_task = asyncio.create_task(
                _session_cleanup_later(session_id, SESSION_GRACE_SECONDS),
                name=f"cleanup[reconnect:{session_id}]",
            )


async def _inbound_pump(state: _SessionState, ws: WebSocket) -> None:
    """Read inbound frames until the WS closes, dispatcher exits, or stop.

    Shared by both the new-session and reconnect flows. On
    :class:`WebSocketDisconnect` the caller's ``finally`` schedules the
    30s grace cleanup so a brief network blip doesn't tear down the
    in-flight session.
    """
    config = state.config
    stop_event = state.stop_event
    dispatcher_task = state.dispatcher_task
    if dispatcher_task is None:
        return

    while True:
        if dispatcher_task.done() or stop_event.is_set():
            return
        try:
            msg = await asyncio.wait_for(ws.receive_text(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
        except WebSocketDisconnect:
            logger.info(
                "client disconnected mid-session",
                extra={
                    "event": LOG_EVENT_SESSION_LIFECYCLE,
                    "session_id": state.session_id,
                },
            )
            return
        try:
            evt = json.loads(msg)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        evt_type = evt.get("type")
        if evt_type == "stop_session":
            stop_event.set()
            return
        if evt_type == "update_config":
            # P2.1 hot config update. Mutates the shared config
            # in place + bumps version; dispatcher / judge_task
            # pick up new field values on next read. Judge-task
            # snapshot (model_copy) guarantees any in-flight
            # candidate evaluation is unaffected.
            new_version = _apply_config_update(config, evt.get("config"))
            logger.info(
                "update_config applied",
                extra={
                    "event": LOG_EVENT_SESSION_LIFECYCLE,
                    "session_id": state.session_id,
                    "config_version": new_version,
                },
            )


# Sentinel for unblocking ``judge_loop``'s ``get()`` so it can exit on
# shutdown. Not a real candidate — field values are stubs. The
# ``candidate_id`` matches :data:`app.interruption.judge_task.POISON_CANDIDATE_ID`.
_POISON_CANDIDATE = JudgeCandidate(
    candidate_id=POISON_CANDIDATE_ID,
    session_id="",
    speaker="",
    segment_text="",
    segment_order=-1,
    message_id="",
    is_candidate_point=False,
    config_version=0,
)


def _make_on_overload(stop_event: asyncio.Event, ws_out_q: asyncio.Queue):
    """Build the ws_sender's ``on_overload`` callback.

    Closes the session: sets ``stop_event`` (so the Dispatcher exits its
    turn loop) and enqueues an :class:`WSEvent` ``error`` frame so the
    client sees why we're tearing down. Best-effort — if the queue is
    saturated we can't helpfully enqueue anything and just signal stop.
    """

    async def _on_overload() -> None:
        from app.transcript.accumulator import WSEvent

        logger.warning("ws_sender overload triggered; shutting down session")
        err = WSEvent(
            type="error",
            code="ws_protocol_error",
            message="WebSocket send saturated; closing session.",
        )
        try:
            ws_out_q.put_nowait(err)
        except asyncio.QueueFull:
            logger.warning("could not enqueue overload error event (queue full)")
        stop_event.set()

    return _on_overload


async def _send_error(ws: WebSocket, *, code: str, message: str) -> None:
    """Best-effort single error frame before closing the WS."""
    try:
        await ws.send_json({"type": "error", "code": code, "message": message})
    except Exception:
        pass
