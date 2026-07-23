"""Tests for ``app.tts.mimo_client`` (plan P-TTS1 / R3 spike).

The real MiMo endpoint is never called. ``synthesize_segment`` is fed an
in-memory fake ``AsyncOpenAI`` whose ``chat.completions.create`` coroutine
returns a canned response (base64 wav) or raises an openai SDK exception.
We assert the wrapper:

* returns RIFF wav bytes on success and forwards the right request shape,
* maps 401 → :class:`MimoAuthError` (no retry),
* retries 5xx / network / timeout / malformed-payload ≤2 then raises,
* raises :class:`MimoConfigError` when ``MIMO_API_KEY`` is missing.

All backoff sleeps are short-circuited by monkeypatching ``_BACKOFF_SECONDS``
to zero so the retry suite runs fast.
"""

from __future__ import annotations

import base64
import struct
from typing import Optional

import httpx
import pytest
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
)

from app.tts import mimo_client
from app.tts.mimo_client import (
    MimoAuthError,
    MimoConfigError,
    MimoRequestError,
    MimoResponseError,
    synthesize_segment,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_wav(duration_ms: int = 50) -> bytes:
    """Build a tiny but valid PCM wav (silence) for fixture payloads."""
    rate = 8000
    n_samples = int(rate * duration_ms / 1000)
    data = b"\x00\x00" * n_samples
    byte_rate = rate * 2
    block_align = 2
    riff = b"RIFF"
    wave = b"WAVE"
    fmt = b"fmt "
    data_tag = b"data"
    fmt_chunk = struct.pack("<HHIIHH", 1, 1, rate, byte_rate, block_align, 16)
    data_len = len(data)
    fmt_size = len(fmt_chunk)
    return (
        riff
        + struct.pack("<I", 4 + 8 + fmt_size + 8 + data_len)
        + wave
        + fmt
        + struct.pack("<I", fmt_size)
        + fmt_chunk
        + data_tag
        + struct.pack("<I", data_len)
        + data
    )


def _b64_wav(duration_ms: int = 50) -> str:
    return base64.b64encode(_make_wav(duration_ms)).decode("ascii")


class _Audio:
    def __init__(self, data: str) -> None:
        self.data = data


class _Message:
    def __init__(self, data: str) -> None:
        self.audio = _Audio(data)


class _Choice:
    def __init__(self, data: str) -> None:
        self.message = _Message(data)


class _Response:
    def __init__(self, data: str) -> None:
        self.choices = [_Choice(data)]


class _Completions:
    def __init__(self, fake: "_FakeClient") -> None:
        self._fake = fake

    async def create(self, **kwargs):  # noqa: ANN001 - mirrors SDK surface
        self._fake.captured_kwargs = kwargs
        self._fake.call_count += 1
        behavior = self._fake.behaviors[min(
            self._fake.call_count - 1, len(self._fake.behaviors) - 1
        )]
        if isinstance(behavior, BaseException):
            raise behavior
        return behavior


class _Chat:
    def __init__(self, fake: "_FakeClient") -> None:
        self.completions = _Completions(fake)


class _FakeClient:
    """Minimal ``AsyncOpenAI`` double."""

    def __init__(self, behaviors) -> None:
        self.behaviors = behaviors
        self.call_count = 0
        self.captured_kwargs: Optional[dict] = None
        self.chat = _Chat(self)


def _req() -> httpx.Request:
    return httpx.Request("POST", "https://api.xiaomimimo.com/v1/chat/completions")


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    """Collapse retry backoff to zero so the retry suite is fast."""
    monkeypatch.setattr(mimo_client, "_BACKOFF_SECONDS", (0.0, 0.0))


@pytest.fixture(autouse=True)
def _reset_singleton():
    mimo_client.reset_mimo_client_cache()
    yield
    mimo_client.reset_mimo_client_cache()


# ---------------------------------------------------------------------------
# Success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synthesize_success_returns_riff_wav() -> None:
    fake = _FakeClient([_Response(_b64_wav())])
    wav = await synthesize_segment("测试", "白桦", "温和", client=fake)
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert fake.call_count == 1
    # Request shape (spike contract).
    kw = fake.captured_kwargs
    assert kw["model"] == mimo_client.MIMO_TTS_MODEL
    assert kw["messages"] == [
        {"role": "user", "content": "温和"},
        {"role": "assistant", "content": "测试"},
    ]
    assert kw["audio"] == {"format": "wav", "voice": "白桦"}


# ---------------------------------------------------------------------------
# Auth (no retry)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_401_raises_auth_error_without_retry() -> None:
    err = AuthenticationError(
        "bad key",
        response=httpx.Response(status_code=401, request=_req()),
        body=None,
    )
    fake = _FakeClient([err, err, err])
    with pytest.raises(MimoAuthError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == 1, "401 must not be retried"


@pytest.mark.asyncio
async def test_401_via_status_error_raises_auth_error() -> None:
    """A bare APIStatusError with status 401 also maps to MimoAuthError."""
    err = APIStatusError(
        "unauthorized",
        response=httpx.Response(status_code=401, request=_req()),
        body=None,
    )
    fake = _FakeClient([err, err])
    with pytest.raises(MimoAuthError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == 1


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_500_retried_then_raises_request_error() -> None:
    err = APIStatusError(
        "boom",
        response=httpx.Response(status_code=500, request=_req()),
        body=None,
    )
    fake = _FakeClient([err, err, err])
    with pytest.raises(MimoRequestError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    # initial + MAX_RETRIES (2) = 3 attempts
    assert fake.call_count == mimo_client.MAX_RETRIES + 1


@pytest.mark.asyncio
async def test_500_then_success_retries_and_returns() -> None:
    err = APIStatusError(
        "boom",
        response=httpx.Response(status_code=503, request=_req()),
        body=None,
    )
    fake = _FakeClient([err, _Response(_b64_wav())])
    wav = await synthesize_segment("x", "白桦", "t", client=fake)
    assert wav[:4] == b"RIFF"
    assert fake.call_count == 2


@pytest.mark.asyncio
async def test_timeout_retried_then_raises_request_error() -> None:
    err = APITimeoutError(request=_req())
    fake = _FakeClient([err, err, err])
    with pytest.raises(MimoRequestError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == mimo_client.MAX_RETRIES + 1


@pytest.mark.asyncio
async def test_connection_error_retried_then_raises_request_error() -> None:
    err = APIConnectionError(message="refused", request=_req())
    fake = _FakeClient([err, err, err])
    with pytest.raises(MimoRequestError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == mimo_client.MAX_RETRIES + 1


# ---------------------------------------------------------------------------
# Malformed payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_4xx_raises_request_error_no_retry() -> None:
    err = APIStatusError(
        "bad",
        response=httpx.Response(status_code=400, request=_req()),
        body=None,
    )
    fake = _FakeClient([err, err])
    with pytest.raises(MimoRequestError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == 1


@pytest.mark.asyncio
async def test_missing_audio_data_raises_response_error_after_retry() -> None:
    bad = _Response("")  # empty audio.data
    fake = _FakeClient([bad, bad, bad])
    with pytest.raises(MimoResponseError):
        await synthesize_segment("x", "白桦", "t", client=fake)
    assert fake.call_count == mimo_client.MAX_RETRIES + 1


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_missing_api_key_raises_config_error(monkeypatch) -> None:
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    mimo_client.reset_mimo_client_cache()
    with pytest.raises(MimoConfigError):
        mimo_client.get_mimo_client()


def test_singleton_reuses_client(monkeypatch) -> None:
    monkeypatch.setenv("MIMO_API_KEY", "fake-key")
    mimo_client.reset_mimo_client_cache()
    c1 = mimo_client.get_mimo_client()
    c2 = mimo_client.get_mimo_client()
    assert c1 is c2


def test_resolve_model_defaults_to_mimo_v2(monkeypatch) -> None:
    monkeypatch.delenv("MIMO_TTS_MODEL", raising=False)
    assert mimo_client._resolve_model() == "mimo-v2.5-tts"


def test_resolve_model_env_override(monkeypatch) -> None:
    monkeypatch.setenv("MIMO_TTS_MODEL", "custom-tts-v1")
    assert mimo_client._resolve_model() == "custom-tts-v1"
