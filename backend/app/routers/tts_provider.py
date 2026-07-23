"""TTS provider configuration API (MiMo-protocol, front-end configurable).

Mirrors the LLM provider API in ``app/main.py`` (``GET/POST /api/provider``)
so users can configure TTS from the front end the same way: base_url /
api_key / model / two voices, written atomically to ``.env``. The TTS
client stays MiMo-protocol (``chat.completions + audio``); this endpoint
only makes the previously hard-coded knobs runtime-configurable.

Routes (mounted under ``/api/tts-provider`` by main.py's ``include_router``):

* ``GET  /api/tts-provider`` — current config for form init (never echoes the
  api key; returns ``key_set`` + ``available_voices`` for the dropdowns).
* ``POST /api/tts-provider`` — atomic ``.env`` rewrite of the 5 TTS keys +
  ``load_dotenv(override=True)`` + clear the MiMo client singleton.

The 5 ``.env`` keys managed here:
``MIMO_API_KEY`` / ``MIMO_BASE_URL`` / ``MIMO_TTS_MODEL`` /
``TTS_VOICE_PRIMARY`` / ``TTS_VOICE_SECONDARY``. ``api_key=""`` on POST means
"leave the existing key untouched" (same contract as the LLM provider).
"""

from __future__ import annotations

import logging

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.env_config import atomic_write_env, parse_env_text, resolve_env_path
from app.tts.mimo_client import MIMO_BASE_URL, reset_mimo_client_cache
from app.tts.voice_mapping import AVAILABLE_VOICES

logger = logging.getLogger("opentalk.tts_provider")

router = APIRouter(prefix="/api/tts-provider", tags=["tts-provider"])

_DEFAULT_MODEL = "mimo-v2.5-tts"
_DEFAULT_VOICE_PRIMARY = "白桦"
_DEFAULT_VOICE_SECONDARY = "茉莉"


class TtsProviderUpdate(BaseModel):
    """Front-end payload for ``POST /api/tts-provider``.

    ``api_key`` is optional: empty / None means "leave the existing key
    untouched" so users can change model / voices without re-entering the
    secret. The endpoint never returns the key itself.
    """

    api_key: str = ""
    base_url: str = ""
    model: str = ""
    voice_primary: str = ""
    voice_secondary: str = ""


@router.get("")
async def get_tts_provider() -> dict:
    """Return current TTS provider config for front-end form init.

    Never returns the API key value — only ``key_set`` (whether ``.env``
    currently has a non-empty ``MIMO_API_KEY``). ``available_voices`` is the
    single source of truth for the two voice dropdowns.
    """
    env_path = resolve_env_path()
    key_set = False
    base_url = ""
    model = ""
    voice_primary = ""
    voice_secondary = ""
    if env_path.is_file():
        lookup = {
            k: v for k, v, _ in parse_env_text(env_path.read_text(encoding="utf-8")) if k
        }
        key_set = bool(lookup.get("MIMO_API_KEY"))
        base_url = lookup.get("MIMO_BASE_URL", "") or ""
        model = lookup.get("MIMO_TTS_MODEL", "") or ""
        voice_primary = lookup.get("TTS_VOICE_PRIMARY", "") or ""
        voice_secondary = lookup.get("TTS_VOICE_SECONDARY", "") or ""
    # Fall back to built-in defaults when .env is missing / partial.
    return {
        "base_url": base_url or MIMO_BASE_URL,
        "model": model or _DEFAULT_MODEL,
        "voice_primary": voice_primary or _DEFAULT_VOICE_PRIMARY,
        "voice_secondary": voice_secondary or _DEFAULT_VOICE_SECONDARY,
        "available_voices": list(AVAILABLE_VOICES),
        "key_set": key_set,
    }


@router.post("")
async def update_tts_provider(payload: TtsProviderUpdate) -> dict:
    """Update the TTS provider by atomically rewriting ``.env``.

    After the write we reload env vars and clear the MiMo client singleton so
    subsequent synthesis picks up the new credentials / model / voices.
    Voice overrides are read live from env by ``resolve_voice`` (no cache).
    """
    env_path = resolve_env_path()
    updates = {
        "MIMO_API_KEY": payload.api_key.strip() or None,  # None = leave untouched
        "MIMO_BASE_URL": payload.base_url.strip() or "",
        "MIMO_TTS_MODEL": payload.model.strip() or "",
        "TTS_VOICE_PRIMARY": payload.voice_primary.strip() or "",
        "TTS_VOICE_SECONDARY": payload.voice_secondary.strip() or "",
    }
    try:
        present = atomic_write_env(env_path, updates)
    except OSError as exc:
        logger.error("failed to rewrite .env at %s: %s", env_path, exc)
        raise HTTPException(
            status_code=500, detail=f"failed to write .env: {exc}"
        ) from exc

    load_dotenv(env_path, override=True)
    reset_mimo_client_cache()

    return {
        "ok": True,
        "key_set": present.get("MIMO_API_KEY", False),
        "base_url": payload.base_url.strip(),
        "model": payload.model.strip(),
        "voice_primary": payload.voice_primary.strip(),
        "voice_secondary": payload.voice_secondary.strip(),
    }


__all__ = ["router"]
