"""Floor-state machine for the Dispatcher (plan §4.2, §5 P1.4).

Defines the lifecycle states a session moves through and a pure transition
function. The Dispatcher owns the runtime state instance; this module is
side-effect-free so unit tests can table-drive every legal + illegal edge.

State graph (plan §4.2)::

    IDLE ──start_session──▶ A_SPEAKING
    A_SPEAKING ──judge_yes_interrupt──▶ B_SPEAKING
    A_SPEAKING ──agent_natural_end──▶ B_SPEAKING
    A_SPEAKING ──max_monologue_hit──▶ B_SPEAKING
    B_SPEAKING ──(symmetric)──▶ A_SPEAKING
    A_SPEAKING | B_SPEAKING ──max_turns_hit | stop──▶ STOPPING
    IDLE ──stop──▶ STOPPING          (allow graceful stop before start)
    any ──error──▶ ERROR             (terminal-ish; only export_partial exits)
    ERROR ──export_partial──▶ STOPPING
    STOPPING ──finalize_done──▶ STOPPED

Invariants the table enforces:

* At most one speaker active at a time — A_SPEAKING / B_SPEAKING are the
  only "speaking" states and transitions between them always go through a
  single event (judge / natural_end / max_monologue).
* ``STOPPED`` is terminal — no events leave it.
* ``ERROR`` only exits via ``export_partial`` (forces STOPPING → STOPPED),
  matching plan §4.2 "任意异常路径必须经过 STOPPING→STOPPED".
"""

from __future__ import annotations

from enum import Enum


class FloorState(str, Enum):
    """All states a session floor can occupy (plan §4.2)."""

    IDLE = "idle"
    A_SPEAKING = "a_speaking"
    B_SPEAKING = "b_speaking"
    END = "end"  # Pseudo-state kept for forward-compat with spec; unused now.
    ERROR = "error"
    STOPPING = "stopping"
    STOPPED = "stopped"


class FloorEvent(str, Enum):
    """Events the Dispatcher emits at transition points.

    Names mirror plan §4.2 transition labels. ``STOP`` covers both
    ``stop_session`` from the client and Dispatcher-internal graceful-stop.
    """

    START_SESSION = "start_session"
    JUDGE_YES_INTERRUPT = "judge_yes_interrupt"
    AGENT_NATURAL_END = "agent_natural_end"
    MAX_MONOLOGUE_HIT = "max_monologue_hit"
    MAX_TURNS_HIT = "max_turns_hit"
    STOP = "stop"
    ERROR = "error"
    EXPORT_PARTIAL = "export_partial"
    FINALIZE_DONE = "finalize_done"


class InvalidTransition(Exception):
    """Raised when a (state, event) pair has no defined target state."""


# The canonical transition table. Every entry is a legal edge. Anything not
# listed raises :class:`InvalidTransition` (with one exception: the
# ``ERROR`` event fans out from any non-terminal state — handled in
# :func:`transition` to avoid duplicating the state list here).
_TRANSITIONS: dict[tuple[FloorState, FloorEvent], FloorState] = {
    # Session start
    (FloorState.IDLE, FloorEvent.START_SESSION): FloorState.A_SPEAKING,
    # A → B
    (FloorState.A_SPEAKING, FloorEvent.JUDGE_YES_INTERRUPT): FloorState.B_SPEAKING,
    (FloorState.A_SPEAKING, FloorEvent.AGENT_NATURAL_END): FloorState.B_SPEAKING,
    (FloorState.A_SPEAKING, FloorEvent.MAX_MONOLOGUE_HIT): FloorState.B_SPEAKING,
    # B → A (symmetric)
    (FloorState.B_SPEAKING, FloorEvent.JUDGE_YES_INTERRUPT): FloorState.A_SPEAKING,
    (FloorState.B_SPEAKING, FloorEvent.AGENT_NATURAL_END): FloorState.A_SPEAKING,
    (FloorState.B_SPEAKING, FloorEvent.MAX_MONOLOGUE_HIT): FloorState.A_SPEAKING,
    # Either speaker → STOPPING (graceful / max_turns)
    (FloorState.A_SPEAKING, FloorEvent.MAX_TURNS_HIT): FloorState.STOPPING,
    (FloorState.B_SPEAKING, FloorEvent.MAX_TURNS_HIT): FloorState.STOPPING,
    (FloorState.A_SPEAKING, FloorEvent.STOP): FloorState.STOPPING,
    (FloorState.B_SPEAKING, FloorEvent.STOP): FloorState.STOPPING,
    # Allow stop before the session ever starts (client disconnected early).
    (FloorState.IDLE, FloorEvent.STOP): FloorState.STOPPING,
    # Error recovery — partial export → STOPPING → STOPPED.
    (FloorState.ERROR, FloorEvent.EXPORT_PARTIAL): FloorState.STOPPING,
    (FloorState.STOPPING, FloorEvent.FINALIZE_DONE): FloorState.STOPPED,
    # Repeated finalize/stop are no-ops on already-stopping sessions; useful
    # when the finally block re-enters cleanup paths under exception.
    (FloorState.STOPPING, FloorEvent.STOP): FloorState.STOPPING,
    (FloorState.STOPPED, FloorEvent.STOP): FloorState.STOPPED,
}

# States from which an unrecoverable error can fire (i.e. all non-terminal).
# Terminal = STOPPED; STOPPING is allowed to error too (a finalize-time
# catastrophe), funneling back through ERROR → re-export → STOPPING.
_ERRORABLE_STATES: frozenset[FloorState] = frozenset(
    {
        FloorState.IDLE,
        FloorState.A_SPEAKING,
        FloorState.B_SPEAKING,
        FloorState.STOPPING,
    }
)


def transition(state: FloorState, event: FloorEvent) -> FloorState:
    """Return the destination state for ``(state, event)``.

    Special cases (kept out of the table for clarity):

    * ``ERROR`` event fans out from every non-terminal state — any of
      :data:`_ERRORABLE_STATES` → :class:`FloorState.ERROR`.
    * If we are already in ``ERROR`` and another ``ERROR`` event fires
      (e.g. a second failure during partial export), we stay in ``ERROR``
      rather than raising — the recovery path is idempotent.

    Raises
    ------
    InvalidTransition
        If no edge is defined. The Dispatcher treats this as a fatal bug
        (its outermost try/except still catches and forces ERROR).
    """
    if not isinstance(state, FloorState):
        raise TypeError(f"state must be FloorState, got {type(state).__name__}")
    if not isinstance(event, FloorEvent):
        raise TypeError(f"event must be FloorEvent, got {type(event).__name__}")

    # ERROR event: fan-out from any non-terminal state, idempotent on ERROR.
    if event is FloorEvent.ERROR:
        if state is FloorState.ERROR:
            return FloorState.ERROR
        if state in _ERRORABLE_STATES:
            return FloorState.ERROR
        # STOPPED is terminal; we don't allow resuscitation.
        raise InvalidTransition(
            f"cannot ERROR from terminal state {state.value}"
        )

    key = (state, event)
    target = _TRANSITIONS.get(key)
    if target is None:
        raise InvalidTransition(
            f"illegal transition: {state.value} --{event.value}--> ?"
        )
    return target


def is_terminal(state: FloorState) -> bool:
    """True for states that admit no further useful transitions."""
    return state in (FloorState.STOPPED, FloorState.ERROR)


__all__ = [
    "FloorState",
    "FloorEvent",
    "InvalidTransition",
    "transition",
    "is_terminal",
]
