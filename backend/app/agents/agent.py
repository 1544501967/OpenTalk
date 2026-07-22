"""Agent abstraction layer (plan §4.1, §5 P1.3 + P1.3.1).

An :class:`Agent` owns a persona / role / stance and exposes a single
``stream_sentences`` async generator that the Dispatcher pulls from. The
generator is *pull-based*: the Dispatcher awaits each ``Segment`` one at a
time and, on interruption, breaks out of the loop and calls
``agent_iter.aclose()``.

Cancellation contract (plan P1.3.1) — four paths, all unit-tested:

1. **Normal completion** — the inner ``stream_chat`` async generator runs to
   ``StopAsyncIteration``; ``split_into_sentences`` flushes its tail; the
   ``finally`` block runs ``inner.aclose()`` (a no-op on an exhausted
   generator) and the underlying SDK stream is released inside ``stream_chat``.
2. **Consumer break + aclose** — the caller breaks out of ``async for`` and
   invokes ``await agent_iter.aclose()``; ``GeneratorExit`` is raised at the
   ``yield`` point, the ``finally`` block calls ``inner.aclose()``, which
   propagates ``GeneratorExit`` into ``stream_chat`` and triggers its own
   ``finally`` to release the SDK stream.
3. **LLM stream mid-flight error** — ``stream_chat`` raises ``LLMError``; the
   error propagates through ``split_into_sentences`` and out of the agent
   generator unchanged.
4. **aclose failure** — if ``inner.aclose()`` itself raises (because the
   underlying SDK stream's close failed), the agent does **not** suppress it:
   the error is logged and re-raised so the Dispatcher can transition to
   ``ERROR`` (plan §4.2.1 ``internal_error``).

Key invariant (plan §4.5): ``interrupt_tendency`` is consumed **only** by the
Judge — it must never appear in the agent's system prompt. ``_build_messages``
is the single construction site for the prompt and is exhaustively tested.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

from app.config import InterruptConfig
from app.llm.client import LLMError, stream_chat
from app.llm.sentence_stream import Segment, split_into_sentences

logger = logging.getLogger("opentalk.agent")

# How many most-recent history turns to inject into the system prompt.
# Plan §4.1 mentions "最近 K 轮"; we default to 6 to bound prompt size while
# giving the model enough prior context to stay coherent.
HISTORY_WINDOW_K: int = 6


@dataclass
class DialogueContext:
    """Per-turn dialogue context handed to :meth:`Agent.stream_sentences`.

    Attributes
    ----------
    topic:
        The session topic (e.g. "远程办公是否降低创造力").
    history:
        Most-recent-first-not-required list of prior turns. Each entry is a
        dict with the shape ``{"speaker": <agent_id>, "role": <role>,
        "text": <utterance>}``. The agent keeps only the last ``K`` entries
        (see :data:`HISTORY_WINDOW_K`) and formats them into the prompt.
    config:
        Optional :class:`InterruptConfig` carried for forward-compatibility
        (P1.5+ Judge consumption). The Agent itself does **not** read
        interrupt-tuning fields — they belong to the Judge / Dispatcher.
    """

    topic: str
    history: list[dict[str, str]] = field(default_factory=list)
    config: Optional[InterruptConfig] = None


@dataclass
class Agent:
    """One dialogue participant.

    Fields
    ------
    id:
        Stable speaker identifier used in WS events and transcript
        (``agents[*].id``). Examples: ``"host"``, ``"guest"``.
    role:
        Human-readable role label (``"主持人"`` / ``"嘉宾"``).
    persona:
        Full persona prompt text — the bulk of the system prompt.
    stance:
        Concise stance description on the topic (e.g. "支持远程办公提升效率").
    interrupt_tendency:
        Float in ``[0, 1]`` consumed **only** by the Judge (plan §4.5).
        Never injected into the system prompt.
    main_model:
        Model id forwarded to ``stream_chat``.
    temperature:
        Sampling temperature forwarded to ``stream_chat``.
    llm_client:
        Optional pre-built client passed straight to ``stream_chat``; this is
        the primary test injection point (see ``test_agent.py``).
    """

    id: str
    role: str
    persona: str
    stance: str
    interrupt_tendency: float = 0.5
    main_model: str = "gpt-4.1-mini"
    temperature: float = 0.7
    llm_client: Optional[Any] = None

    # ------------------------------------------------------------------
    # Prompt construction
    # ------------------------------------------------------------------
    def _build_system_prompt(self, ctx: DialogueContext) -> str:
        """Assemble the system prompt.

        Order (deterministic, asserted in tests):

        1. Persona block (``self.persona``).
        2. Role guidance — short, fixed copy explaining what the role does.
        3. Topic.
        4. Stance.

        Deliberately **excludes** ``interrupt_tendency`` (plan §4.5: it is
        Judge-only metadata).
        """
        return (
            f"{self.persona}\n\n"
            f"【角色说明】你正在以「{self.role}」身份参与一场双人对话。"
            f"请严格基于上述人设发言，每句以自然标点（。！？.!?）结尾，"
            f"避免一次性输出完整段落。\n\n"
            f"【话题】{ctx.topic}\n\n"
            f"【立场】{self.stance}\n"
        )

    def _build_messages(self, ctx: DialogueContext) -> list[dict[str, str]]:
        """Build the OpenAI chat messages list for this turn.

        System prompt first; then the last ``HISTORY_WINDOW_K`` history turns,
        each rendered as ``assistant`` if the original speaker was this agent
        and ``user`` otherwise (so the model sees a coherent back-and-forth
        transcript without leaking peer internals).
        """
        messages: list[dict[str, str]] = [
            {"role": "system", "content": self._build_system_prompt(ctx)}
        ]
        has_history = False
        for h in ctx.history[-HISTORY_WINDOW_K:]:
            speaker = h.get("speaker", "")
            text = h.get("text", "")
            if not text:
                continue
            role = "assistant" if speaker == self.id else "user"
            messages.append({"role": role, "content": text})
            has_history = True
        # P1.8: GLM / OpenAI-compatible endpoints reject a messages list with
        # only a system role (智谱 code 1214 "messages 参数非法"). When there
        # is no history yet (first turn), seed a user turn so the request is
        # well-formed and the model has a turn to respond to.
        if not has_history:
            messages.append({
                "role": "user",
                "content": f"请以「{self.role}」身份，就话题「{ctx.topic}」开始第一段发言。",
            })
        return messages

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------
    async def stream_sentences(
        self, ctx: DialogueContext
    ) -> AsyncIterator[Segment]:
        """Yield :class:`Segment` objects one sentence at a time.

        The generator is pull-based: the Dispatcher calls ``async for seg in
        agent.stream_sentences(ctx)``. To interrupt, the Dispatcher breaks out
        of the loop **and** calls ``await agent_iter.aclose()`` — that
        ``aclose`` is what releases the underlying SDK HTTP stream.

        Resource lifecycle (plan P1.3.1):

        * ``inner`` is the async generator returned by :func:`stream_chat`.
        * On any exit path (normal, broken, error) the ``finally`` block
          explicitly closes ``inner``. ``aclose`` on an already-exhausted
          generator is a no-op, so calling it unconditionally is safe.
        * If ``inner.aclose()`` itself raises (the underlying SDK stream's
          close failed), the agent **does not** suppress the error: it logs
          and re-raises so the Dispatcher can transition to ``ERROR``.
        """
        messages = self._build_messages(ctx)
        logger.debug(
            "agent %s stream_sentences start: model=%s msgs=%d",
            self.id,
            self.main_model,
            len(messages),
        )

        inner = stream_chat(
            self.main_model,
            messages,
            self.temperature,
            client=self.llm_client,
        )
        try:
            async for segment in split_into_sentences(inner):
                yield segment
        finally:
            # Idempotent: a no-op if ``inner`` already exhausted.
            try:
                await inner.aclose()
            except Exception as exc:
                # Plan P1.3.1: do not silently swallow. Log + re-raise so the
                # Dispatcher can transition to ERROR (plan §4.2.1
                # ``internal_error``).
                logger.error(
                    "agent %s: inner stream aclose failed: %s",
                    self.id,
                    exc,
                )
                raise


__all__ = [
    "Agent",
    "DialogueContext",
    "HISTORY_WINDOW_K",
    "LLMError",
]
