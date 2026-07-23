"""Integration tests for ``GET/POST /api/tts-provider`` (app.routers.tts_provider).

Mirrors test_provider_api.py's isolation contract: every case points
``OPENTALK_ENV_PATH`` at a temp ``.env`` and snapshots the MiMo client cache
so the POST handler's ``reset_mimo_client_cache`` can't poison sibling tests.
The real ``backend/.env`` is never touched.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.routers.tts_provider as tts_provider_mod
from app.env_config import parse_env_text
from app.main import app
from app.tts.mimo_client import MIMO_BASE_URL
from app.tts.voice_mapping import AVAILABLE_VOICES

# POST's load_dotenv(override=True) writes these into os.environ process-wide;
# snapshot + restore so sibling tests (voice_mapping / synthesizer) don't see
# leaked TTS_VOICE_* overrides.
_TTS_ENV_KEYS = (
    "MIMO_API_KEY",
    "MIMO_BASE_URL",
    "MIMO_TTS_MODEL",
    "TTS_VOICE_PRIMARY",
    "TTS_VOICE_SECONDARY",
)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENTALK_ENV_PATH", str(env_path))
    saved_env = {k: os.environ.get(k) for k in _TTS_ENV_KEYS}
    from app.tts import mimo_client

    saved_client = mimo_client._cached_client
    yield env_path
    mimo_client._cached_client = saved_client
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _read_env(env_path: Path) -> dict[str, str]:
    return {k: v for k, v, _ in parse_env_text(env_path.read_text(encoding="utf-8")) if k}


# ---------------------------------------------------------------------------
# GET /api/tts-provider
# ---------------------------------------------------------------------------


def test_get_returns_defaults_when_env_empty(isolated_env, client) -> None:
    body = client.get("/api/tts-provider").json()
    assert body["base_url"] == MIMO_BASE_URL
    assert body["model"] == "mimo-v2.5-tts"
    assert body["voice_primary"] == "白桦"
    assert body["voice_secondary"] == "茉莉"
    assert body["available_voices"] == list(AVAILABLE_VOICES)
    assert body["key_set"] is False
    assert "api_key" not in body  # key value never echoed


def test_get_reads_existing_env_and_does_not_echo_key(isolated_env, client) -> None:
    isolated_env.write_text(
        "MIMO_API_KEY=sk-real\nMIMO_BASE_URL=https://custom/v1\n"
        "MIMO_TTS_MODEL=my-tts\nTTS_VOICE_PRIMARY=苏打\nTTS_VOICE_SECONDARY=冰糖\n",
        encoding="utf-8",
    )
    body = client.get("/api/tts-provider").json()
    assert body["base_url"] == "https://custom/v1"
    assert body["model"] == "my-tts"
    assert body["voice_primary"] == "苏打"
    assert body["voice_secondary"] == "冰糖"
    assert body["key_set"] is True
    assert "api_key" not in body


# ---------------------------------------------------------------------------
# POST /api/tts-provider
# ---------------------------------------------------------------------------


def test_post_writes_all_five_keys(isolated_env, client) -> None:
    r = client.post(
        "/api/tts-provider",
        json={
            "api_key": "sk-new",
            "base_url": "https://x/v1",
            "model": "mymodel",
            "voice_primary": "Milo",
            "voice_secondary": "Chloe",
        },
    )
    assert r.status_code == 200
    assert r.json()["key_set"] is True
    lookup = _read_env(isolated_env)
    assert lookup["MIMO_API_KEY"] == "sk-new"
    assert lookup["MIMO_BASE_URL"] == "https://x/v1"
    assert lookup["MIMO_TTS_MODEL"] == "mymodel"
    assert lookup["TTS_VOICE_PRIMARY"] == "Milo"
    assert lookup["TTS_VOICE_SECONDARY"] == "Chloe"


def test_post_empty_api_key_leaves_existing_key(isolated_env, client) -> None:
    isolated_env.write_text("MIMO_API_KEY=sk-existing\n", encoding="utf-8")
    r = client.post(
        "/api/tts-provider",
        json={
            "api_key": "",  # empty → leave untouched
            "base_url": "https://x/v1",
            "model": "mymodel",
            "voice_primary": "白桦",
            "voice_secondary": "茉莉",
        },
    )
    assert r.status_code == 200
    assert r.json()["key_set"] is True
    lookup = _read_env(isolated_env)
    assert lookup["MIMO_API_KEY"] == "sk-existing"  # preserved
    assert lookup["MIMO_BASE_URL"] == "https://x/v1"  # other fields written


def test_post_clears_mimo_client_cache(isolated_env, client, monkeypatch) -> None:
    """POST must reset the MiMo singleton so the next synthesis rebuilds it."""
    calls = {"n": 0}

    def fake_reset() -> None:
        calls["n"] += 1

    monkeypatch.setattr(tts_provider_mod, "reset_mimo_client_cache", fake_reset)
    client.post(
        "/api/tts-provider",
        json={
            "api_key": "sk",
            "base_url": "u",
            "model": "m",
            "voice_primary": "白桦",
            "voice_secondary": "茉莉",
        },
    )
    assert calls["n"] == 1


def test_post_then_get_round_trip(isolated_env, client) -> None:
    client.post(
        "/api/tts-provider",
        json={
            "api_key": "sk-rt",
            "base_url": "https://rt/v1",
            "model": "rt-tts",
            "voice_primary": "苏打",
            "voice_secondary": "冰糖",
        },
    )
    body = client.get("/api/tts-provider").json()
    assert body["base_url"] == "https://rt/v1"
    assert body["model"] == "rt-tts"
    assert body["voice_primary"] == "苏打"
    assert body["voice_secondary"] == "冰糖"
    assert body["key_set"] is True
