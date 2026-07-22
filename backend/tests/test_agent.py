"""Tests for ``app.agents.agent`` (plan §5 P1.3 + P1.3.1).

All four cancellation-contract paths are covered:

1. Normal completion — all segments yielded, inner generator released.
2. Consumer break + explicit ``aclose`` — inner generator's ``finally`` runs.
3. LLM stream mid-flight error — error propagates unchanged (no swallow).
4. ``aclose`` failure — Agent re-raises (does not silently suppress).

Plus prompt-construction invariants (plan §4.5):

* System prompt contains persona / topic / stance.
* System prompt does **not** contain ``interrupt_tendency`` (neither the
  field name nor the literal value).

The real LLM is never called — ``stream_chat`` is monkeypatched at the module
reference (``app.agents.agent.stream_chat``) with in-memory async generators
that give deterministic, observable behavior.
"""

from __future__ import annotations

from typing import AsyncIterator

import pytest

from app.agents import agent as agent_module
from app.agents.agent import Agent, DialogueContext, HISTORY_WINDOW_K, LLMError
from app.agents.personas import host_guest
from app.llm.sentence_stream import Segment


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_agent(**overrides) -> Agent:
    """Build a host agent with sane defaults; tests override fields."""
    base = dict(
        id="host",
        role="主持人",
        persona="你是一位中文播客主持人。",
        stance="保持中立，引导嘉宾深入。",
        interrupt_tendency=0.6,
    )
    base.update(overrides)
    return Agent(**base)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

async def test_build_messages_injects_persona_topic_stance_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """System prompt contains persona / topic / stance; **not** interrupt_tendency.

    Plan §4.5: ``interrupt_tendency`` is Judge-only metadata and must never
    leak into the system prompt. We assert neither the field name nor the
    literal numeric value appears in the constructed prompt.
    """
    captured: list[dict] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        captured.extend(messages)
        return
        yield  # pragma: no cover - make this an async generator

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent(interrupt_tendency=0.6)
    ctx = DialogueContext(topic="远程办公是否降低创造力？")

    # Drain the (empty) stream so messages get captured.
    async for _ in agent.stream_sentences(ctx):
        pass

    assert len(captured) >= 1
    system_msg = captured[0]
    assert system_msg["role"] == "system"
    body = system_msg["content"]

    # Positive invariants.
    assert "主持人" in body  # persona / role
    assert "远程办公是否降低创造力？" in body  # topic
    assert "保持中立" in body  # stance

    # P2.3: dialogue-quality directives present in the role-guidance section.
    assert "避免重复" in body
    assert "引用" in body
    assert "推进" in body

    # Negative invariant (plan §4.5 — the load-bearing assertion).
    assert "interrupt_tendency" not in body
    assert "0.6" not in body  # the literal value must not appear either


async def test_build_messages_renders_history_with_correct_role_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prior turns by this agent render as ``assistant``; others as ``user``.

    Also verifies the HISTORY_WINDOW_K cap: turns older than K are dropped.
    """
    captured: list[dict] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        captured.extend(messages)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    # Build a history longer than HISTORY_WINDOW_K so we can verify truncation.
    history = []
    for i in range(HISTORY_WINDOW_K + 3):
        history.append({"speaker": "host", "role": "主持人", "text": f"host-{i}"})
        history.append({"speaker": "guest", "role": "嘉宾", "text": f"guest-{i}"})

    ctx = DialogueContext(topic="T", history=history)
    async for _ in agent.stream_sentences(ctx):
        pass

    # First message is system; the rest are the rendered history.
    rendered = captured[1:]
    assert len(rendered) == HISTORY_WINDOW_K  # only last K turns kept

    # Every rendered message is either assistant (own turn) or user (peer).
    roles = [m["role"] for m in rendered]
    assert all(r in ("assistant", "user") for r in roles)
    # Since the last K entries alternate guest/host, and the window is even,
    # we expect at least one of each role in the window.
    assert "assistant" in roles
    assert "user" in roles


async def test_build_messages_tags_peer_turns_with_role_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2.3: peer (user) turns are prefixed with the peer's role label.

    Own (assistant) turns are not tagged — the chat-format ``assistant`` role
    already identifies them. Peer turns get a ``【<role>】`` prefix so the
    model can naturally cite / respond to "嘉宾 刚才提到 X".
    """
    captured: list[dict] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        captured.extend(messages)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(
        topic="T",
        history=[
            {"speaker": "host", "role": "主持人", "text": "我方观点 A。"},
            {"speaker": "guest", "role": "嘉宾", "text": "对方观点 B。"},
        ],
    )
    async for _ in agent.stream_sentences(ctx):
        pass

    rendered = captured[1:]
    assert len(rendered) == 2
    # Own turn kept as-is.
    assert rendered[0] == {"role": "assistant", "content": "我方观点 A。"}
    # Peer turn prefixed with the peer's role label.
    assert rendered[1] == {"role": "user", "content": "【嘉宾】对方观点 B。"}


# ---------------------------------------------------------------------------
# Cancellation contract — path 1: normal completion
# ---------------------------------------------------------------------------

async def test_normal_completion_yields_all_segments_and_releases_inner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Path 1: full consumption produces all segments; inner finally ran once."""
    inner_finally_calls: list[str] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        try:
            for tok in ["你好。", "我是主持人。", "我们今天聊远程办公。"]:
                yield tok
        finally:
            inner_finally_calls.append("closed")

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(topic="T")

    segments: list[Segment] = []
    async for seg in agent.stream_sentences(ctx):
        segments.append(seg)

    # Segments produced correctly — concatenation equals the joined input.
    assert "".join(s.text for s in segments) == "你好。我是主持人。我们今天聊远程办公。"
    # Each segment is well-formed (non-empty text).
    assert all(s.text for s in segments)
    # The inner generator's finally was invoked exactly once.
    assert inner_finally_calls == ["closed"]


# ---------------------------------------------------------------------------
# Cancellation contract — path 2: consumer break + explicit aclose
# ---------------------------------------------------------------------------

async def test_break_and_aclose_releases_inner_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Path 2: ``break`` + explicit ``aclose`` triggers inner ``finally``."""
    inner_finally_calls: list[str] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        try:
            # Many sentences so the consumer can break mid-stream.
            for i in range(20):
                yield f"第{i}句。"
        finally:
            inner_finally_calls.append("closed")

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(topic="T")

    agen = agent.stream_sentences(ctx)
    consumed: list[Segment] = []
    async for seg in agen:
        consumed.append(seg)
        break  # simulate Dispatcher interruption

    # Explicit close — this is the contract from plan P1.3.1.
    await agen.aclose()

    # Exactly one segment consumed before the break.
    assert len(consumed) == 1
    # Inner generator's finally ran during aclose propagation.
    assert inner_finally_calls == ["closed"]


# ---------------------------------------------------------------------------
# Cancellation contract — path 3: LLM stream mid-flight error
# ---------------------------------------------------------------------------

async def test_llm_stream_error_propagates_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Path 3: an error from ``stream_chat`` propagates through unchanged.

    The agent must not swallow or wrap the error; the Dispatcher relies on
    receiving the original ``LLMError`` to map it to ``llm_timeout`` /
    ``internal_error`` (plan §4.2.1).
    """
    inner_finally_calls: list[str] = []

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        try:
            yield "第一句。"
            raise LLMError("simulated llm mid-stream failure")
        finally:
            inner_finally_calls.append("closed")

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(topic="T")

    segments: list[Segment] = []
    with pytest.raises(LLMError, match="simulated llm mid-stream failure"):
        async for seg in agent.stream_sentences(ctx):
            segments.append(seg)

    # One segment was produced before the failure.
    assert len(segments) == 1
    # The inner generator's finally still ran — no resource leak.
    assert inner_finally_calls == ["closed"]


# ---------------------------------------------------------------------------
# Cancellation contract — path 4: aclose failure is not suppressed
# ---------------------------------------------------------------------------

async def test_inner_aclose_failure_is_not_suppressed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Path 4: when ``inner.aclose()`` itself raises, the agent re-raises.

    Plan P1.3.1: the agent must not silently swallow close-side failures; it
    must surface them so the Dispatcher can transition to ERROR. We also
    assert a log record is emitted at ERROR level (observability for the
    Dispatcher's ERROR transition).
    """
    close_failure_message = "simulated close failure"

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        try:
            yield "第一句。"
            yield "第二句。"
        finally:
            raise RuntimeError(close_failure_message)

    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(topic="T")

    agen = agent.stream_sentences(ctx)
    consumed: list[Segment] = []
    async for seg in agen:
        consumed.append(seg)
        break

    with caplog.at_level("ERROR", logger="opentalk.agent"):
        with pytest.raises(RuntimeError, match=close_failure_message):
            await agen.aclose()

    # Exactly one segment was consumed before the break.
    assert len(consumed) == 1
    # An ERROR log was emitted — proves the agent didn't silently swallow.
    assert any(
        rec.levelname == "ERROR" and rec.name == "opentalk.agent"
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# No leaked coroutine / dangling tasks after early termination
# ---------------------------------------------------------------------------

async def test_no_dangling_tasks_after_aclose(monkeypatch: pytest.MonkeyPatch) -> None:
    """After break + aclose, no asyncio task is left dangling.

    A regression here would mean the inner ``stream_chat`` generator did not
    terminate — which in production would leak the underlying HTTP stream /
    its read coroutine.
    """
    import asyncio

    async def fake_stream_chat(model, messages, temperature, *, client=None):
        try:
            for i in range(100):
                yield f"句{ i }。"
        finally:
            # Marker so we can assert the generator truly entered cleanup.
            fake_stream_chat.cleaned = True  # type: ignore[attr-defined]

    fake_stream_chat.cleaned = False  # type: ignore[attr-defined]
    monkeypatch.setattr(agent_module, "stream_chat", fake_stream_chat)

    agent = _make_agent()
    ctx = DialogueContext(topic="T")

    agen = agent.stream_sentences(ctx)
    async for _ in agen:
        break
    await agen.aclose()

    # Yield control so any lingering coroutine would have a chance to run.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert fake_stream_chat.cleaned is True  # type: ignore[attr-defined]

    # Current task does not count; verify we didn't spawn background tasks.
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current]
    assert pending == [], f"unexpected dangling tasks: {pending!r}"


# ---------------------------------------------------------------------------
# Persona factory
# ---------------------------------------------------------------------------

def test_build_agents_returns_host_guest_pair_with_expected_fields() -> None:
    """``build_agents`` returns a (host, guest) pair with persona/stance set."""
    host, guest = host_guest.build_agents(topic="远程办公")

    assert host.id == "host"
    assert guest.id == "guest"
    assert host.role == "主持人"
    assert guest.role == "嘉宾"

    # Personas are non-empty Chinese text.
    assert host.persona and "主持人" in host.persona
    assert guest.persona and "嘉宾" in guest.persona

    # Stances are populated with examples.
    assert host.stance and guest.stance

    # Default interrupt tendencies (plan P1.3 — host ≈ 0.6, guest ≈ 0.4).
    assert host.interrupt_tendency == pytest.approx(0.6)
    assert guest.interrupt_tendency == pytest.approx(0.4)


def test_build_agents_rejects_unknown_template() -> None:
    """An unknown template name raises ``ValueError`` (only host_guest in P1.3)."""
    with pytest.raises(ValueError, match="unknown template"):
        host_guest.build_agents(template="devils_advocate")


def test_build_agents_clamps_interrupt_tendency_to_unit_interval() -> None:
    """Out-of-range interrupt_tendency values are clamped to ``[0, 1]``."""
    host, guest = host_guest.build_agents(
        topic="X",
        host_interrupt_tendency=5.0,
        guest_interrupt_tendency=-1.0,
    )
    assert host.interrupt_tendency == 1.0
    assert guest.interrupt_tendency == 0.0


def test_build_agents_persona_text_does_not_contain_interrupt_tendency() -> None:
    """The persona text itself must not mention interrupt_tendency.

    Belt-and-suspenders check on the static persona text — guards against a
    future edit that accidentally bakes the Judge-side field into the prompt.
    """
    host, guest = host_guest.build_agents(topic="X")
    for a in (host, guest):
        assert "interrupt_tendency" not in a.persona
        assert "interrupt_tendency" not in a.stance
