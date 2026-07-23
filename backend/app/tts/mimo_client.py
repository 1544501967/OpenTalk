"""MiMo TTS client — OpenAI-compatible, via the ``openai`` SDK (plan §4 / R3 spike).

Spike decision (2026-07-22): the ``openai`` SDK (``AsyncOpenAI``) round-trips
MiMo's ``audio={format:wav, voice}`` field and returns
``choices[0].message.audio.data`` (base64 wav). We therefore use the SDK
directly instead of raw ``httpx`` — this reuses the SDK's connection pooling
/ error normalization and keeps the runtime dependency surface to just
``openai`` (already a main dependency).

Public surface
--------------
* :func:`get_mimo_client` — process-wide singleton accessor (mirrors
  :func:`app.llm.client.get_client`).
* :func:`reset_mimo_client_cache` / :func:`set_client_factory` — test /
  config hooks.
* :func:`synthesize_segment(text, voice, tone_prompt)` — the one call.

Contract
--------
* messages = ``[{role:user, content:tone_prompt}, {role:assistant, content:text}]``
  + ``audio={format:"wav", voice}``.
* Response audio is base64-decoded and RIFF-validated before return.
* 5xx / network / timeout / RIFF-corrupt → retried ≤2 times (0.5s/1s backoff).
* 4xx → not retried; 401 → :class:`MimoAuthError`, other 4xx →
  :class:`MimoRequestError`.
* Per-call timeout 30s.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from typing import Any, Callable, Optional

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
)

logger = logging.getLogger("opentalk.tts.mimo")

MIMO_BASE_URL = "https://api.xiaomimimo.com/v1"
MIMO_TTS_MODEL = "mimo-v2.5-tts"
REQUEST_TIMEOUT: float = 30.0
MAX_RETRIES: int = 2
_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MimoConfigError(RuntimeError):
    """Raised at client construction when ``MIMO_API_KEY`` is missing."""


class MimoAuthError(RuntimeError):
    """401 from MiMo — surfaced as a 502 ``auth`` failure to the client."""


class MimoRequestError(RuntimeError):
    """Non-retriable 4xx, or upstream/network exhaustion after retries."""


class MimoResponseError(RuntimeError):
    """MiMo answered but the payload was unusable (no audio / bad base64 / no RIFF)."""


# ---------------------------------------------------------------------------
# Singleton client (mirrors app.llm.client.get_client)
# ---------------------------------------------------------------------------

# Factory callable: takes (api_key, base_url) and returns an AsyncOpenAI-like
# object. Tests inject a fake via ``set_client_factory``.
ClientFactory = Callable[..., Any]

_DEFAULT_FACTORY: ClientFactory = AsyncOpenAI

_factory_override: Optional[ClientFactory] = None
_cached_client: Optional[Any] = None


def set_client_factory(factory: Optional[ClientFactory]) -> None:
    """Install a client factory override (used by tests).

    Passing ``None`` restores the default ``AsyncOpenAI`` factory and clears
    the cached singleton so the next :func:`get_mimo_client` rebuilds it.
    """
    global _factory_override, _cached_client
    _factory_override = factory
    _cached_client = None


def reset_mimo_client_cache() -> None:
    """Clear the cached singleton so the next access rebuilds it from env."""
    global _cached_client
    _cached_client = None


def _resolve_env() -> tuple[Optional[str], str]:
    """Read ``MIMO_API_KEY`` and the optional base-url override from the env."""
    api_key = os.environ.get("MIMO_API_KEY") or None
    base_url = os.environ.get("MIMO_BASE_URL") or MIMO_BASE_URL
    return api_key, base_url


def _resolve_model() -> str:
    """Return the TTS model id, overridable via ``MIMO_TTS_MODEL`` env.

    Defaults to :data:`MIMO_TTS_MODEL` (``mimo-v2.5-tts``) so behavior is
    unchanged unless the provider-config API wrote a custom model.
    """
    return os.environ.get("MIMO_TTS_MODEL") or MIMO_TTS_MODEL


def get_mimo_client() -> Any:
    """Return a process-wide singleton ``AsyncOpenAI`` pointed at MiMo.

    Raises :class:`MimoConfigError` eagerly when ``MIMO_API_KEY`` is absent so
    callers never proceed into a request that is guaranteed to 401.
    """
    global _cached_client
    if _cached_client is not None:
        return _cached_client

    api_key, base_url = _resolve_env()
    if not api_key:
        raise MimoConfigError(
            "MIMO_API_KEY is not set; cannot build MiMo TTS client"
        )

    factory = _factory_override or _DEFAULT_FACTORY
    try:
        _cached_client = factory(api_key=api_key, base_url=base_url)
    except Exception as exc:  # pragma: noCover - defensive
        raise MimoConfigError(f"failed to construct MiMo client: {exc}") from exc
    return _cached_client


# ---------------------------------------------------------------------------
# Core call
# ---------------------------------------------------------------------------


def _extract_wav(resp: Any) -> bytes:
    """Pull ``choices[0].message.audio.data`` out of the SDK response, decode,
    and validate the RIFF header.

    Raises :class:`MimoResponseError` for any structural problem so the caller's
    retry loop can decide whether to try again.
    """
    try:
        message = resp.choices[0].message
        data = message.audio.data
    except (AttributeError, IndexError, TypeError) as exc:
        raise MimoResponseError(
            f"MiMo response missing choices[0].message.audio.data: {exc}"
        ) from exc
    if not data:
        raise MimoResponseError("MiMo response audio.data is empty")

    try:
        wav = base64.b64decode(data, validate=False)
    except Exception as exc:
        raise MimoResponseError(f"base64 decode failed: {exc}") from exc

    if len(wav) < 12 or wav[0:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise MimoResponseError(
            "MiMo audio is not a valid WAV (missing RIFF/WAVE header)"
        )
    return wav


async def _backoff(attempt: int) -> None:
    """Sleep the exponential backoff for ``attempt`` (0-indexed)."""
    idx = min(attempt, len(_BACKOFF_SECONDS) - 1)
    await asyncio.sleep(_BACKOFF_SECONDS[idx])


async def synthesize_segment(
    text: str,
    voice: str,
    tone_prompt: str,
    *,
    client: Optional[Any] = None,
) -> bytes:
    """Synthesize one segment via MiMo and return wav ``bytes``.

    Parameters
    ----------
    text:
        The text to speak (becomes the ``role:assistant`` message).
    voice:
        MiMo voice id (one of :data:`AVAILABLE_VOICES`).
    tone_prompt:
        Prosody description (becomes the ``role:user`` message); usually
        :func:`resolve_voice`'s sibling :func:`resolve_tone` output.
    client:
        Optional pre-built client (primary test injection point). If omitted,
        :func:`get_mimo_client` is used.

    Raises
    ------
    MimoAuthError
        401.
    MimoRequestError
        Non-retriable 4xx, or retries exhausted on 5xx / network / timeout.
    MimoResponseError
        Retries exhausted on malformed payloads (no audio / bad base64 / no RIFF).
    """
    used_client = client if client is not None else get_mimo_client()
    messages = [
        {"role": "user", "content": tone_prompt},
        {"role": "assistant", "content": text},
    ]
    request_kwargs = dict(
        model=_resolve_model(),
        messages=messages,
        audio={"format": "wav", "voice": voice},
        timeout=REQUEST_TIMEOUT,
    )

    last_exc: Optional[BaseException] = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = await used_client.chat.completions.create(**request_kwargs)
            return _extract_wav(resp)
        except AuthenticationError as exc:
            # 401 — never retry, never mask.
            raise MimoAuthError(f"MiMo auth failed (401): {exc}") from exc
        except MimoResponseError as exc:
            # Malformed payload — retry once more per plan §7 risk table.
            last_exc = exc
            if attempt < MAX_RETRIES:
                logger.warning(
                    "mimo response malformed (attempt %d/%d): %s; retrying",
                    attempt + 1,
                    MAX_RETRIES + 1,
                    exc,
                )
                await _backoff(attempt)
                continue
            raise
        except APIStatusError as exc:
            status = getattr(exc, "status_code", None)
            if status is not None and status >= 500 and attempt < MAX_RETRIES:
                last_exc = exc
                logger.warning(
                    "mimo %d (attempt %d/%d); retrying",
                    status,
                    attempt + 1,
                    MAX_RETRIES + 1,
                )
                await _backoff(attempt)
                continue
            if status == 401:
                raise MimoAuthError(f"MiMo auth failed (401): {exc}") from exc
            raise MimoRequestError(
                f"MiMo request failed (status={status}): {exc}"
            ) from exc
        except (APITimeoutError, APIConnectionError) as exc:
            last_exc = exc
            if attempt < MAX_RETRIES:
                logger.warning(
                    "mimo network/timeout (attempt %d/%d): %s; retrying",
                    attempt + 1,
                    MAX_RETRIES + 1,
                    exc,
                )
                await _backoff(attempt)
                continue
            raise MimoRequestError(
                f"MiMo network/timeout after {MAX_RETRIES + 1} attempts: {exc}"
            ) from exc
    # Defensive: loop exited without returning — should be unreachable.
    raise MimoRequestError(
        f"MiMo synthesize_segment exhausted retries: {last_exc}"
    )


__all__ = [
    "MIMO_BASE_URL",
    "MIMO_TTS_MODEL",
    "REQUEST_TIMEOUT",
    "MAX_RETRIES",
    "MimoConfigError",
    "MimoAuthError",
    "MimoRequestError",
    "MimoResponseError",
    "get_mimo_client",
    "reset_mimo_client_cache",
    "set_client_factory",
    "synthesize_segment",
]
