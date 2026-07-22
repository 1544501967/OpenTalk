"""Tests for ``app.llm.client``.

The real LLM is never called. We feed ``stream_chat`` an in-memory fake client
that mimics the ``openai.AsyncOpenAI`` streaming surface (``chat.completions.
create(..., stream=True)`` -> async iterator of chunks with ``choices[0].delta.
content``) and assert that the wrapper:

* yields non-empty deltas in order and drops empty/None ones,
* forwards ``model`` / ``messages`` / ``temperature`` / ``stream=True`` to the
  underlying client,
* wraps any create-side or iteration-side exception in :class:`LLMError`,
* reads ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` from the environment on
  ``get_client()`` and supports a factory override for test injection.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Iterable, List, Optional
from unittest.mock import MagicMock

import pytest

from app.llm import client as llm_client
from app.llm.client import LLMError, get_client, set_client_factory, stream_chat


# ---------------------------------------------------------------------------
# Fakes that mimic the openai streaming surface
# ---------------------------------------------------------------------------

class _FakeChunk(SimpleNamespace):
    """One streaming chunk: ``chunk.choices[0].delta.content``."""

    @classmethod
    def of(cls, content: Optional[str]) -> "_FakeChunk":
        return cls(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


class _FakeStream:
    """Async iterator over a list of contents; raises if ``error`` is set."""

    def __init__(self, contents: Iterable[Optional[str]]) -> None:
        self._contents = list(contents)
        self._i = 0

    def __aiter__(self) -> "_FakeStream":
        return self

    async def __anext__(self) -> _FakeChunk:
        if self._i < len(self._contents):
            c = self._contents[self._i]
            self._i += 1
            return _FakeChunk.of(c)
        raise StopAsyncIteration


class _FakeCompletions:
    """Records the kwargs passed to ``create`` and returns the prepared stream."""

    def __init__(self, contents: Iterable[Optional[str]]) -> None:
        self._contents = list(contents)
        self.last_kwargs: dict = {}

    async def create(self, **kwargs):  # type: ignore[no-untyped-def]
        self.last_kwargs = dict(kwargs)
        return _FakeStream(list(self._contents))


class _FakeClient:
    """Top-level fake: exposes ``chat.completions.create`` like AsyncOpenAI."""

    def __init__(self, contents: Iterable[Optional[str]]) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(contents))


# ---------------------------------------------------------------------------
# stream_chat behavior
# ---------------------------------------------------------------------------

async def test_stream_chat_yields_non_empty_deltas_in_order() -> None:
    """Non-empty deltas are yielded in order; empty / None chunks are skipped."""
    fake = _FakeClient(["Hello", "", None, " world", "!"])

    out: List[str] = []
    async for delta in stream_chat(
        "gpt-4.1-mini",
        [{"role": "user", "content": "hi"}],
        0.5,
        client=fake,
    ):
        out.append(delta)

    assert out == ["Hello", " world", "!"]


async def test_stream_chat_forwards_kwargs_to_underlying_client() -> None:
    """``model`` / ``messages`` / ``temperature`` / ``stream=True`` are forwarded."""
    fake = _FakeClient(["ok"])
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    async for _ in stream_chat("m", msgs, 0.42, client=fake):
        pass

    kw = fake.chat.completions.last_kwargs
    assert kw["model"] == "m"
    assert kw["messages"] == msgs
    assert kw["temperature"] == 0.42
    assert kw["stream"] is True


async def test_stream_chat_accepts_non_list_messages_iterable() -> None:
    """``messages`` may be a generator or tuple; ``stream_chat`` must materialize it."""
    fake = _FakeClient(["x"])

    def gen() -> Iterable[dict]:
        yield {"role": "user", "content": "hi"}

    async for _ in stream_chat("m", gen(), 0.1, client=fake):
        pass

    kw = fake.chat.completions.last_kwargs
    # The wrapper passes a fresh list to the SDK; verify content survived.
    assert kw["messages"] == [{"role": "user", "content": "hi"}]


async def test_stream_chat_wraps_create_failure_as_llm_error() -> None:
    """Any exception from ``chat.completions.create`` surfaces as :class:`LLMError`."""
    class _BoomCompletions:
        async def create(self, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("connection refused")

    bad = SimpleNamespace(chat=SimpleNamespace(completions=_BoomCompletions()))

    with pytest.raises(LLMError) as ei:
        async for _ in stream_chat("m", [], 0.5, client=bad):
            pass
    assert "connection refused" in str(ei.value)


async def test_stream_chat_wraps_iteration_failure_as_llm_error() -> None:
    """An exception raised mid-iteration surfaces as :class:`LLMError`."""
    class _BoomStream:
        def __aiter__(self) -> "_BoomStream":
            return self

        async def __anext__(self):
            raise RuntimeError("server closed stream")

    class _BoomCompletions:
        async def create(self, **kwargs):  # type: ignore[no-untyped-def]
            return _BoomStream()

    bad = SimpleNamespace(chat=SimpleNamespace(completions=_BoomCompletions()))

    with pytest.raises(LLMError) as ei:
        async for _ in stream_chat("m", [], 0.5, client=bad):
            pass
    assert "interrupted" in str(ei.value)


async def test_stream_chat_skips_malformed_chunks() -> None:
    """Chunks without ``choices[0].delta.content`` are silently skipped."""
    class _WeirdChunk(SimpleNamespace):
        pass

    class _MixedStream:
        def __init__(self) -> None:
            self._items = [
                _FakeChunk.of("good"),
                _WeirdChunk(choices=[]),  # empty choices list -> IndexError
                _WeirdChunk(),            # no choices attr -> AttributeError
                _FakeChunk.of("tail"),
            ]
            self._i = 0

        def __aiter__(self) -> "_MixedStream":
            return self

        async def __anext__(self):
            if self._i >= len(self._items):
                raise StopAsyncIteration
            item = self._items[self._i]
            self._i += 1
            return item

    class _WeirdCompletions:
        async def create(self, **kwargs):  # type: ignore[no-untyped-def]
            return _MixedStream()

    weird = SimpleNamespace(chat=SimpleNamespace(completions=_WeirdCompletions()))

    out: List[str] = []
    async for delta in stream_chat("m", [], 0.5, client=weird):
        out.append(delta)

    # Only the well-formed deltas make it through.
    assert out == ["good", "tail"]


# ---------------------------------------------------------------------------
# get_client / set_client_factory
# ---------------------------------------------------------------------------

def _reset_client_state() -> None:
    """Clear the cached singleton and factory override; used between tests."""
    set_client_factory(None)


async def test_get_client_reads_env_for_api_key_and_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """``OPENAI_API_KEY`` and ``OPENAI_BASE_URL`` are read on first access."""
    _reset_client_state()
    try:
        captured: dict = {}

        def factory(**kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return MagicMock(name="fake-async-openai-client")

        set_client_factory(factory)

        monkeypatch.setenv("OPENAI_API_KEY", "test-key-123")
        monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")

        # ``get_client`` is sync — call directly.
        get_client()

        assert captured["api_key"] == "test-key-123"
        assert captured["base_url"] == "http://localhost:11434/v1"
    finally:
        _reset_client_state()


async def test_get_client_caches_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_client`` returns the same instance on repeated calls."""
    _reset_client_state()
    try:
        instances: List[object] = []

        def factory(**kwargs):  # type: ignore[no-untyped-def]
            inst = object()
            instances.append(inst)
            return inst

        set_client_factory(factory)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

        a = get_client()
        b = get_client()
        c = get_client()

        assert a is b is c
        # Factory called exactly once (lazy singleton).
        assert len(instances) == 1
    finally:
        _reset_client_state()


async def test_set_client_factory_resets_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switching the factory rebuilds the cached client."""
    _reset_client_state()
    try:
        n_a: List[int] = []
        n_b: List[int] = []

        def factory_a(**kwargs):  # type: ignore[no-untyped-def]
            n_a.append(1)
            return object()

        def factory_b(**kwargs):  # type: ignore[no-untyped-def]
            n_b.append(1)
            return object()

        set_client_factory(factory_a)
        get_client()
        get_client()
        assert len(n_a) == 1 and not n_b

        set_client_factory(factory_b)
        get_client()
        get_client()
        assert len(n_a) == 1 and len(n_b) == 1
    finally:
        _reset_client_state()
