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
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ValidationError

from app.agents.personas.host_guest import build_agents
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
    DEFAULT_WS_OUT_Q_MAXSIZE,
    ws_sender_loop,
)
from app.interruption.judge_task import (
    POISON_CANDIDATE_ID,
    judge_loop,
)
from app.llm.client import reset_client_cache
from app.transcript.accumulator import TranscriptAccumulator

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

# Directory exporter writes into. Overridable via env for tests / deployments.
TRANSCRIPTS_DIR: Path = Path(os.environ.get("OPEN_TALK_TRANSCRIPTS_DIR", "transcripts"))

# Conservative session-id whitelist (blocks path traversal). Allow alnum +
# ``-`` + ``_``; reject anything that could escape the transcripts dir.
_SESSION_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok"}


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


@app.websocket("/ws/session")
async def ws_session(ws: WebSocket) -> None:
    """Full session loop (plan §5 P1.4).

    Protocol (plan §4.3):

    * client → server: ``{"type": "start_session", "topic": "...",
      "template": "host_guest", "config": {...}}`` then optionally
      ``{"type": "stop_session"}``.
    * server → client: ``session_started`` / ``turn_started`` / ``sentence``
      / ``interruption`` / ``turn_ended`` / ``session_ended`` / ``error``.

    Wiring:

    1. Accept the WS, await ``start_session``.
    2. Build the agent pair + accumulator + three queues (``ws_out_q``,
       ``judge_in_q``, ``judge_out_q``).
    3. Start the ws_sender task (drains ``ws_out_q`` → ``ws.send_json``)
       and the mock judge task (drains ``judge_in_q`` → ``judge_out_q``).
    4. Start :func:`run_session` as a task; concurrently await inbound
       frames so the client can send ``stop_session``.
    5. On ``stop_session`` or :class:`WebSocketDisconnect`, set the
       ``stop_event`` so :func:`run_session` exits gracefully between
       turns.
    """
    await ws.accept()

    # ----- 1. wait for start_session -----
    try:
        first = await ws.receive_text()
    except WebSocketDisconnect:
        logger.info("client disconnected before start_session")
        return

    try:
        payload = json.loads(first)
    except json.JSONDecodeError:
        await _send_error(ws, code="ws_protocol_error", message="invalid JSON start frame")
        return

    if not isinstance(payload, dict) or payload.get("type") != "start_session":
        await _send_error(ws, code="ws_protocol_error", message="expected start_session frame")
        return

    topic = str(payload.get("topic", "")).strip()
    template = str(payload.get("template", "host_guest"))
    if not topic:
        await _send_error(ws, code="ws_protocol_error", message="start_session.topic is required")
        return

    try:
        config = InterruptConfig(**(payload.get("config") or {}))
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

    # ----- 2. build agents / accumulator / queues -----
    try:
        agent_a, agent_b = build_agents(template=template, topic=topic)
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

    # Judge task needs the interrupter's persona + interrupt_tendency for
    # the LLM prompt (plan §4.5). Index both speakers by id.
    agent_registry: dict = {agent_a.id: agent_a, agent_b.id: agent_b}

    # ----- 3. start helper tasks -----
    sender_task = asyncio.create_task(
        ws_sender_loop(
            ws,
            ws_out_q,
            on_overload=_make_on_overload(stop_event, ws_out_q),
        ),
        name="ws_sender",
    )
    judge_task = asyncio.create_task(
        _run_judge_with_restart(
            judge_in_q,
            judge_out_q,
            agent_registry=agent_registry,
            topic=topic,
            config=config,
            stop_event=stop_event,
        ),
        name="judge",
    )

    # ----- 4. start dispatcher + inbound-pump loop -----
    dispatcher_task = asyncio.create_task(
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
            out_dir=TRANSCRIPTS_DIR,
            max_turns=max_turns,
            judge_timeout=DEFAULT_JUDGE_TIMEOUT,
            overload_timeout=DEFAULT_OVERLOAD_TIMEOUT,
            stop_event=stop_event,
        ),
        name="dispatcher",
    )

    # Inbound pump: read frames until disconnect / stop_session / dispatcher exit.
    try:
        while True:
            if dispatcher_task.done() or stop_event.is_set():
                break
            try:
                msg = await asyncio.wait_for(ws.receive_text(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except WebSocketDisconnect:
                logger.info("client disconnected mid-session")
                stop_event.set()
                break
            try:
                evt = json.loads(msg)
            except json.JSONDecodeError:
                continue
            if isinstance(evt, dict) and evt.get("type") == "stop_session":
                stop_event.set()
                break
    finally:
        # Signal helpers to wind down, then wait for them so we don't leak.
        stop_event.set()
        # Make sure dispatcher exits (it might be blocked on a Judge wait).
        if not dispatcher_task.done():
            try:
                await asyncio.wait_for(dispatcher_task, timeout=10.0)
            except asyncio.TimeoutError:
                dispatcher_task.cancel()
                try:
                    await dispatcher_task
                except (asyncio.CancelledError, Exception):
                    pass
        # Unblock the judge loop's ``await judge_in_q.get()`` so it can
        # observe the poison sentinel and exit cleanly.
        try:
            judge_in_q.put_nowait(_POISON_CANDIDATE)
        except Exception:
            pass
        for t in (judge_task, sender_task):
            if not t.done():
                try:
                    await asyncio.wait_for(t, timeout=5.0)
                except asyncio.TimeoutError:
                    t.cancel()
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass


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
