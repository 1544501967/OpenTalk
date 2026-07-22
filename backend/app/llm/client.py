"""Anthropic-protocol LLM streaming client.

Wraps ``anthropic.AsyncAnthropic`` behind a small injectable surface so that
callers (``app.agents.agent``) and tests do not depend on the SDK directly:

* ``get_client()`` — process-wide singleton accessor, lazily built from env.
* ``set_client_factory(...)`` — test/diagnostic hook to inject a mock.
* ``reset_client_cache()`` — clear the cached singleton (provider-config API).
* ``stream_chat(model, messages, temperature)`` — async generator of text deltas.

``stream_chat`` accepts **OpenAI-style** messages (system / user / assistant
dicts, as built by ``Agent._build_messages``) and converts them to Anthropic's
format (system as a top-level param + user-first alternating messages). This
keeps callers SDK-agnostic.

Plan reference: §4.1 (llm 模块职责), §5 P1.2. Uses the Anthropic protocol so
the GLM ``/api/anthropic`` endpoint (and models like ``glm-5.2`` that have
credit on that endpoint) work directly.
"""

from __future__ import annotations

import logging
import os
from typing import Any, AsyncIterator, Callable, Iterable, Optional

from anthropic import AsyncAnthropic

logger = logging.getLogger("opentalk.llm")


class LLMError(RuntimeError):
    """Raised when the LLM streaming call cannot be initiated or completes badly.

    The Dispatcher treats this as an L1 Agent failure (plan §4.2.1) and maps it
    to the ``llm_timeout`` / ``internal_error`` WS error code depending on cause.
    """


# Factory callable: takes kwargs (api_key, base_url) and returns an
# AsyncAnthropic-like client. Tests inject a mock via ``set_client_factory``.
ClientFactory = Callable[..., Any]

_DEFAULT_FACTORY: ClientFactory = AsyncAnthropic

# Module-level override point; tests call ``set_client_factory`` to inject a
# mock. ``None`` means "use the default ``AsyncAnthropic`` constructor".
_factory_override: Optional[ClientFactory] = None

# Cached singleton; reset whenever the factory override changes or the provider
# config is rewritten.
_cached_client: Optional[Any] = None


def set_client_factory(factory: Optional[ClientFactory]) -> None:
    """Install a client factory override (used by tests).

    Passing ``None`` restores the default ``AsyncAnthropic`` factory and clears
    the cached singleton so subsequent ``get_client()`` calls rebuild it.
    """
    global _factory_override, _cached_client
    _factory_override = factory
    _cached_client = None


def reset_client_cache() -> None:
    """Clear the cached singleton client so the next ``get_client()`` rebuilds it.

    Used by the provider-config REST handler (``POST /api/provider``) after it
    rewrites ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` in ``.env`` and reloads
    ``os.environ``.
    """
    global _cached_client
    _cached_client = None


def _resolve_env() -> tuple[Optional[str], Optional[str]]:
    """Read API key / base URL from the environment on demand.

    Prefers ``OPENAI_API_KEY`` (the project's canonical env var, shared with
    the provider-config UI); falls back to ``ANTHROPIC_API_KEY`` for native
    Anthropic deployments.
    """
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY") or None
    base_url = os.environ.get("OPENAI_BASE_URL") or None
    return api_key, base_url


def get_client() -> Any:
    """Return a process-wide singleton Anthropic client.

    Reads ``OPENAI_API_KEY`` (or ``ANTHROPIC_API_KEY``) and ``OPENAI_BASE_URL``
    from the environment on first access (so tests can ``monkeypatch.setenv``
    lazily). ``OPENAI_BASE_URL`` is forwarded verbatim — this is how the GLM
    ``/api/anthropic`` endpoint (or any Anthropic-compatible gateway) is wired.
    """
    global _cached_client
    if _cached_client is not None:
        return _cached_client

    api_key, base_url = _resolve_env()
    factory = _factory_override or _DEFAULT_FACTORY

    kwargs: dict[str, Any] = {}
    if api_key is not None:
        kwargs["api_key"] = api_key
    if base_url is not None:
        kwargs["base_url"] = base_url

    try:
        _cached_client = factory(**kwargs)
    except Exception as exc:  # pragma: noCover - defensive
        raise LLMError(f"failed to construct Anthropic client: {exc}") from exc

    return _cached_client


def _to_anthropic(
    messages: Iterable[dict[str, str]],
) -> tuple[str, list[dict[str, str]]]:
    """Convert OpenAI-style messages to Anthropic's (system, messages) shape.

    Anthropic requires the first message to be ``user`` and user/assistant to
    alternate. We:

    1. Merge every ``system`` row into one top-level system string (Anthropic
       takes system out-of-band, not as a message).
    2. Keep ``user`` / ``assistant`` rows in order.
    3. If the first kept row is ``assistant`` (this agent spoke first, so its
       own prior turn leads the history), prepend a short ``user`` turn so the
       request is well-formed.
    """
    system_parts: list[str] = []
    out: list[dict[str, str]] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if role == "system":
            if content:
                system_parts.append(content)
        elif role in ("user", "assistant"):
            out.append({"role": role, "content": content})
    if out and out[0]["role"] == "assistant":
        out.insert(0, {"role": "user", "content": "(接着对方刚才的话，继续这场对话)"})
    return "\n\n".join(system_parts), out


async def stream_chat(
    model: str,
    messages: Iterable[dict[str, str]],
    temperature: float = 0.7,
    *,
    client: Optional[Any] = None,
    max_tokens: int = 1024,
) -> AsyncIterator[str]:
    """Stream chat completions as text deltas via the Anthropic messages API.

    Parameters
    ----------
    model:
        Model identifier (e.g. ``glm-5.2``).
    messages:
        OpenAI-style chat messages (system / user / assistant dicts); converted
        to Anthropic format internally by :func:`_to_anthropic`.
    temperature:
        Sampling temperature, forwarded verbatim.
    client:
        Optional pre-built client. If omitted, ``get_client()`` is used — this
        is the primary injection point for unit tests.
    max_tokens:
        Anthropic requires an explicit cap; 1024 is enough for one agent turn
        (sentence-stream splits it into segments).

    Yields
    ------
    str
        Each non-empty text delta from the streaming response.

    Raises
    ------
    LLMError
        If the underlying call raises (timeout, auth, connection, etc.) so the
        Dispatcher has a single exception type to handle. Consumer-side
        ``aclose()`` cleanly aborts the in-flight HTTP stream via the
        ``async with`` context manager (cancellation contract, plan P1.3.1).
    """
    used_client = client if client is not None else get_client()
    if not isinstance(messages, list):
        messages = list(messages)
    system, msgs = _to_anthropic(messages)

    logger.debug(
        "stream_chat start: model=%s temperature=%.2f msgs=%d",
        model,
        temperature,
        len(msgs),
    )

    try:
        async with used_client.messages.stream(
            model=model,
            system=system,
            messages=msgs,
            max_tokens=max_tokens,
            temperature=temperature,
        ) as stream:
            async for text in stream.text_stream:
                if text:
                    yield text
    except Exception as exc:
        logger.warning("stream_chat failed: %s", exc)
        raise LLMError(f"Anthropic stream failed: {exc}") from exc
