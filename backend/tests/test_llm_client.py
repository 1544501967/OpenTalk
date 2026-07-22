"""Tests for ``app.llm.client`` (Anthropic protocol).

The real LLM is never called. ``stream_chat`` is fed an in-memory fake client
that mimics the anthropic streaming surface (``client.messages.stream(...)``
returns an async context manager whose ``stream.text_stream`` is an async
iterator of ``str`` deltas). We assert the wrapper:

* yields non-empty deltas in order and drops empty/None ones,
* converts OpenAI-style messages to Anthropic shape (system top-level, user-first),
* forwards ``model`` / ``system`` / ``messages`` / ``temperature`` / ``max_tokens``,
* wraps any enter- or iteration-side exception in :class:`LLMError`,
* reads ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` from the environment on
  ``get_client()`` and supports a factory override for test injection.
"""

from __future__ import annotations

from typing import Iterable, List, Optional

import pytest

from app.llm.client import LLMError, get_client, set_client_factory, stream_chat


# ---------------------------------------------------------------------------
# Fakes that mimic the anthropic streaming surface
# ---------------------------------------------------------------------------


class _FakeTextStream:
    """Async iterator of ``str`` deltas (mimics ``stream.text_stream``).

    Set ``error_at``/``error`` to raise ``error`` once the iteration index
    reaches ``error_at`` (used to exercise mid-stream failures).
    """

    def __init__(self, items: Iterable[Optional[str]]) -> None:
        self._items = list(items)
        self._i = 0
        self.error_at: Optional[int] = None
        self.error: Optional[BaseException] = None

    def __aiter__(self) -> "_FakeTextStream":
        return self

    async def __anext__(self) -> str:
        if self.error_at is not None and self._i >= self.error_at and self.error is not None:
            exc = self.error
            self.error = None  # one-shot
            raise exc
        if self._i < len(self._items):
            v = self._items[self._i]
            self._i += 1
            return v or ""
        raise StopAsyncIteration


class _FakeMessageStream:
    """The async context manager returned by ``messages.stream()``."""

    def __init__(
        self,
        items: Iterable[Optional[str]],
        kwargs: dict,
        enter_error: Optional[BaseException] = None,
    ) -> None:
        self.kwargs = kwargs
        self._enter_error = enter_error
        self.text_stream = _FakeTextStream(items)

    async def __aenter__(self) -> "_FakeMessageStream":
        if self._enter_error is not None:
            raise self._enter_error
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _FakeMessages:
    """Records kwargs passed to ``stream`` and returns the prepared stream."""

    def __init__(
        self,
        items: Iterable[Optional[str]],
        enter_error: Optional[BaseException] = None,
    ) -> None:
        self._items = list(items)
        self._enter_error = enter_error
        self.last_kwargs: dict = {}
        self.last_stream: Optional[_FakeMessageStream] = None

    def stream(self, **kwargs):  # type: ignore[no-untyped-def]
        self.last_kwargs = dict(kwargs)
        self.last_stream = _FakeMessageStream(self._items, kwargs, self._enter_error)
        return self.last_stream


class _FakeClient:
    """Top-level fake: exposes ``messages.stream`` like AsyncAnthropic."""

    def __init__(
        self,
        items: Iterable[Optional[str]],
        enter_error: Optional[BaseException] = None,
    ) -> None:
        self.messages = _FakeMessages(items, enter_error)


# ---------------------------------------------------------------------------
# stream_chat behavior
# ---------------------------------------------------------------------------


async def test_stream_chat_yields_non_empty_deltas_in_order() -> None:
    """Non-empty deltas are yielded in order; empty / None chunks are skipped."""
    fake = _FakeClient(["Hello", "", None, " world", "!"])

    out: List[str] = []
    async for delta in stream_chat(
        "glm-5.2",
        [{"role": "user", "content": "hi"}],
        0.5,
        client=fake,
    ):
        out.append(delta)

    assert out == ["Hello", " world", "!"]


async def test_stream_chat_converts_messages_to_anthropic_system_toplevel() -> None:
    """OpenAI ``system`` row -> anthropic top-level ``system``; user/assistant kept."""
    fake = _FakeClient(["ok"])
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    async for _ in stream_chat("m", msgs, 0.42, client=fake):
        pass

    kw = fake.messages.last_kwargs
    assert kw["model"] == "m"
    assert kw["temperature"] == 0.42
    assert kw["system"] == "s"
    assert kw["messages"] == [{"role": "user", "content": "u"}]
    assert kw["max_tokens"] == 1024


async def test_stream_chat_prepends_user_when_assistant_first() -> None:
    """anthropic requires user-first; assistant-leading history gets a user prefix."""
    fake = _FakeClient(["ok"])
    msgs = [{"role": "assistant", "content": "我之前说过的"}]

    async for _ in stream_chat("m", msgs, 0.1, client=fake):
        pass

    out_msgs = fake.messages.last_kwargs["messages"]
    assert out_msgs[0]["role"] == "user"
    assert out_msgs[-1] == {"role": "assistant", "content": "我之前说过的"}
    assert len(out_msgs) == 2


async def test_stream_chat_accepts_non_list_messages_iterable() -> None:
    """``messages`` may be a generator or tuple; ``stream_chat`` materializes it."""
    fake = _FakeClient(["x"])

    def gen() -> Iterable[dict]:
        yield {"role": "user", "content": "hi"}

    async for _ in stream_chat("m", gen(), 0.1, client=fake):
        pass

    assert fake.messages.last_kwargs["messages"] == [{"role": "user", "content": "hi"}]


async def test_stream_chat_wraps_stream_enter_failure_as_llm_error() -> None:
    """Any exception from ``messages.stream`` enter surfaces as :class:`LLMError`."""
    bad = _FakeClient([], enter_error=RuntimeError("connection refused"))

    with pytest.raises(LLMError) as ei:
        async for _ in stream_chat("m", [{"role": "user", "content": "x"}], 0.5, client=bad):
            pass
    assert "connection refused" in str(ei.value)


async def test_stream_chat_wraps_iteration_failure_as_llm_error() -> None:
    """An exception raised mid-iteration surfaces as :class:`LLMError`."""
    fake = _FakeClient(["good", "boom"])
    # Configure the stream to raise on the 2nd delta (after yielding "good").
    # We patch the stream right after enter by hooking the fake's stream build.

    class _DelayedErrorMessages(_FakeMessages):
        def stream(self, **kwargs):  # type: ignore[no-untyped-def]
            self.last_kwargs = dict(kwargs)
            s = _FakeMessageStream(["good", "boom"], kwargs)
            s.text_stream.error_at = 1
            s.text_stream.error = RuntimeError("server closed stream")
            self.last_stream = s
            return s

    bad = type("C", (), {"messages": _DelayedErrorMessages(["good", "boom"])})()

    out: List[str] = []
    with pytest.raises(LLMError) as ei:
        async for d in stream_chat("m", [{"role": "user", "content": "x"}], 0.5, client=bad):
            out.append(d)
    assert out == ["good"]  # first delta made it through before the failure
    assert "stream failed" in str(ei.value).lower() or "closed" in str(ei.value)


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
            return object()

        set_client_factory(factory)

        monkeypatch.setenv("OPENAI_API_KEY", "test-key-123")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://open.bigmodel.cn/api/anthropic")

        get_client()

        assert captured["api_key"] == "test-key-123"
        assert captured["base_url"] == "https://open.bigmodel.cn/api/anthropic"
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
        assert len(instances) == 1  # lazy singleton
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
