"""OpenAI-compatible LLM streaming client.

This module wraps ``openai.AsyncOpenAI`` behind a small injectable surface so
that callers (``app.agents.agent``) and tests do not have to depend on the SDK
directly:

* ``get_client()`` — process-wide singleton accessor, lazily built from env.
* ``set_client_factory(...)`` — test/diagnostic hook to inject a mock.
* ``stream_chat(...)`` — async generator of text deltas.

Plan reference: §4.1 (llm 模块职责), §5 P1.2.
"""

from __future__ import annotations

import logging
import os
from typing import Any, AsyncIterator, Callable, Iterable, Optional, Protocol

from openai import AsyncOpenAI

logger = logging.getLogger("opentalk.llm")


class LLMError(RuntimeError):
    """Raised when the LLM streaming call cannot be initiated or completes badly.

    The Dispatcher treats this as an L1 Agent failure (plan §4.2.1) and maps it
    to the ``llm_timeout`` / ``internal_error`` WS error code depending on cause.
    """


# A "client" only needs to expose the same ``chat.completions.create`` coroutine
# surface that ``openai.AsyncOpenAI`` does. Tests can pass any stub satisfying
# this protocol.
class _ChatCompletionsLike(Protocol):
    async def create(  # noqa: D401 - protocol signature
        self,
        *,
        model: str,
        messages: Iterable[dict[str, str]],
        temperature: float,
        stream: bool,
    ) -> Any: ...


class _ClientLike(Protocol):
    chat: _ChatCompletionsLike


# Factory callable: takes (api_key, base_url) and returns a client-like object.
ClientFactory = Callable[..., _ClientLike]


_DEFAULT_FACTORY: ClientFactory = AsyncOpenAI

# Module-level override point; tests call ``set_client_factory`` to inject a
# mock. ``None`` means "use the default ``AsyncOpenAI`` constructor".
_factory_override: Optional[ClientFactory] = None

# Cached singleton; reset whenever the factory override changes.
_cached_client: Optional[_ClientLike] = None


def set_client_factory(factory: Optional[ClientFactory]) -> None:
    """Install a client factory override (used by tests).

    Passing ``None`` restores the default ``AsyncOpenAI`` factory and clears the
    cached singleton so that subsequent ``get_client()`` calls rebuild it.
    """
    global _factory_override, _cached_client
    _factory_override = factory
    _cached_client = None


def reset_client_cache() -> None:
    """Clear the cached singleton client so the next ``get_client()`` rebuilds it.

    Used by the provider-config REST handler (``POST /api/provider``) after it
    rewrites ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` in ``.env`` and reloads
    ``os.environ``. Without this, ``get_client()`` would keep handing out the
    pre-update singleton built from the old credentials.
    """
    global _cached_client
    _cached_client = None


def _resolve_env() -> tuple[Optional[str], Optional[str]]:
    """Read API key / base URL from the environment on demand.

    Tests that monkeypatch ``os.environ`` therefore take effect even after the
    module is imported.
    """
    api_key = os.environ.get("OPENAI_API_KEY") or None
    base_url = os.environ.get("OPENAI_BASE_URL") or None
    return api_key, base_url


def get_client() -> _ClientLike:
    """Return a process-wide singleton OpenAI-compatible client.

    Reads ``OPENAI_API_KEY`` and ``OPENAI_BASE_URL`` from the environment on
    first access (so tests can ``monkeypatch.setenv`` lazily). When
    ``OPENAI_BASE_URL`` is set we forward it verbatim — this is the Ollama /
    vLLM / Azure-SDK compatible escape hatch (plan §5 P1.2).
    """
    global _cached_client
    if _cached_client is not None:
        return _cached_client

    api_key, base_url = _resolve_env()
    factory = _factory_override or _DEFAULT_FACTORY

    # ``AsyncOpenAI`` accepts base_url=None gracefully (uses default); other
    # factories might not, so we prune kwargs.
    kwargs: dict[str, Any] = {}
    if api_key is not None:
        kwargs["api_key"] = api_key
    if base_url is not None:
        kwargs["base_url"] = base_url

    try:
        _cached_client = factory(**kwargs)
    except Exception as exc:  # pragma: no cover - defensive
        # Re-raise with a clearer message; SDK constructor rarely fails but when
        # it does the default error is opaque (e.g. pydantic validation).
        raise LLMError(f"failed to construct OpenAI client: {exc}") from exc

    return _cached_client


async def stream_chat(
    model: str,
    messages: Iterable[dict[str, str]],
    temperature: float = 0.7,
    *,
    client: Optional[_ClientLike] = None,
) -> AsyncIterator[str]:
    """Stream chat completions as text deltas.

    Parameters
    ----------
    model:
        Model identifier (e.g. ``gpt-4.1-mini``).
    messages:
        OpenAI chat messages list (system / user / assistant dicts).
    temperature:
        Sampling temperature, forwarded verbatim.
    client:
        Optional pre-built client. If omitted, ``get_client()`` is used. This
        is the primary injection point for unit tests.

    Yields
    ------
    str
        Each non-empty ``delta.content`` chunk from the streaming response.

    Raises
    ------
    LLMError
        If the underlying call raises (timeout, auth, connection, etc.) so the
        Dispatcher has a single exception type to handle.
    """
    used_client = client if client is not None else get_client()

    logger.debug(
        "stream_chat start: model=%s temperature=%.2f msgs=%d",
        model,
        temperature,
        len(list(messages)) if isinstance(messages, list) else -1,
    )
    # ``openai`` SDK consumes any iterable for ``messages``; but if it is a
    # generator we just exhausted it for logging — so re-read from the original
    # variable. The SDK calls list() internally; passing a fresh list is safest.
    if not isinstance(messages, list):
        messages = list(messages)

    try:
        stream = await used_client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            stream=True,
        )
    except Exception as exc:
        logger.warning("stream_chat create failed: %s", exc)
        raise LLMError(f"LLM stream create failed: {exc}") from exc

    # Track whether the iteration body already raised; the finally block uses
    # this to decide whether a close-side failure should propagate (clean path)
    # or be suppressed so it does not mask the original ``LLMError``.
    stream_iter_error = False
    try:
        async for chunk in stream:
            # ``chunk`` is ``ChatCompletionChunk``; delta.content may be None
            # (e.g. role-only first chunk, tool-call chunks). Skip empties.
            try:
                delta = chunk.choices[0].delta.content
            except (AttributeError, IndexError, TypeError) as exc:
                logger.debug("skipping malformed chunk: %s", exc)
                continue
            if delta:
                yield delta
    except Exception as exc:
        stream_iter_error = True
        logger.warning("stream_chat iterate failed: %s", exc)
        raise LLMError(f"LLM stream interrupted: {exc}") from exc
    finally:
        # Release the underlying HTTP / SDK stream resource regardless of how
        # we got here: normal StopAsyncIteration, consumer-side ``aclose``
        # (which surfaces here as ``GeneratorExit``), or an iteration error.
        # The OpenAI SDK exposes ``aclose`` on ``AsyncStream`` (also usable as
        # an ``async with`` context manager); test doubles may expose either
        # ``close`` or ``aclose`` — be defensive. Avoid ``return`` here so we
        # don't swallow an in-flight exception or ``GeneratorExit``.
        close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
        if close is None:
            pass  # nothing to release
        else:
            try:
                await close()
            except Exception as exc:
                if stream_iter_error:
                    # Don't mask the in-flight ``LLMError``; log for observability.
                    logger.warning("stream close failed (suppressed): %s", exc)
                else:
                    # Clean path — surface close failures so the Dispatcher can
                    # map them to ``internal_error`` (plan P1.3.1).
                    raise LLMError(f"LLM stream close failed: {exc}") from exc
