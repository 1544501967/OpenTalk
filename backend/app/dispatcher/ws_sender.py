"""Backpressure-aware WebSocket sender (plan §5 P1.4).

Two cooperating pieces live here:

1. :func:`post_event` — used by the Dispatcher to enqueue a
   :class:`~app.transcript.accumulator.WSEvent` on ``ws_out_q`` (a bounded
   ``asyncio.Queue(maxsize=100)``). When the queue is full, droppable events
   (those whose ``type`` starts with ``"debug_"``) are silently discarded,
   in queue order, to make room for protocol-critical events.

2. :func:`ws_sender_loop` — the long-running task that drains ``ws_out_q``
   and calls ``ws.send_json``. A ``None`` sentinel enqueued by the
   Dispatcher signals clean shutdown.

Sustained-overload contract (plan §5 P1.4 "持续满 > 5s"):

* If a non-droppable event cannot be enqueued within ``overload_timeout``
  seconds (default 5.0), :func:`post_event` raises :class:`WSOverload`.
* The :func:`ws_sender_loop` ``on_overload`` callback is invoked when the
  underlying ``ws.send_json`` raises or blocks past ``send_timeout``,
  signalling the Dispatcher (or main route) to tear the session down.
  Both paths converge on "emit ``error{code: ws_protocol_error}`` + partial
  export".

The Dispatcher catches :class:`WSOverload` and threads it through its state
machine as ``ERROR → export_partial → STOPPING → STOPPED``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from app.transcript.accumulator import WSEvent

logger = logging.getLogger("opentalk.ws_sender")

# Default queue capacity between Dispatcher and ws_sender task (plan §5 P1.4).
DEFAULT_WS_OUT_Q_MAXSIZE: int = 100

# Events whose ``type`` starts with this prefix are eligible for dropping
# when the queue is full. Plan §5 P1.4: "调试类事件先丢". The MVP protocol
# has no debug frames, so this is forward-compatible plumbing for P2+.
DROPPABLE_EVENT_PREFIX: str = "debug_"

# Plan §5 P1.4: "持续满 > 5s" triggers overload shutdown.
DEFAULT_OVERLOAD_TIMEOUT: float = 5.0

# Per-send timeout for ``ws.send_json``. If a single send blocks longer
# than this we assume the network or client is wedged and trigger overload.
DEFAULT_SEND_TIMEOUT: float = 5.0


class WSOverload(Exception):
    """Raised by :func:`post_event` when the queue stays full past timeout."""


def is_droppable(event: Any, prefix: str = DROPPABLE_EVENT_PREFIX) -> bool:
    """True if ``event`` may be silently discarded under queue pressure.

    The check is intentionally prefix-based so future ``debug_*`` frames
    (e.g. ``debug_judge_log``, ``debug_latency``) are auto-covered without
    touching this module.
    """
    evt_type = getattr(event, "type", "")
    return isinstance(evt_type, str) and evt_type.startswith(prefix)


def _discard_one_droppable(q: asyncio.Queue, prefix: str) -> bool:
    """Try to remove one droppable event from ``q``'s internal buffer.

    Returns ``True`` on success. ``asyncio.Queue`` stores pending items in
    a ``collections.deque`` named ``_queue``; mutating it from the
    single-threaded event loop is safe (we are the only putter). Size
    accounting (``qsize``, ``full()``) is derived from ``len(_queue)`` so
    removing an item keeps it consistent.

    We do not touch ``_putters`` / ``_getters`` deques because we are
    about to ``put_nowait`` immediately after, which handles wakeups.
    """
    internal = getattr(q, "_queue", None)
    if internal is None:
        return False
    for i, item in enumerate(internal):
        if is_droppable(item, prefix):
            try:
                del internal[i]
                return True
            except (IndexError, TypeError):
                return False
    return False


async def post_event(
    q: asyncio.Queue,
    event: WSEvent,
    *,
    overload_timeout: float = DEFAULT_OVERLOAD_TIMEOUT,
    droppable_prefix: str = DROPPABLE_EVENT_PREFIX,
) -> bool:
    """Enqueue ``event`` on ``q`` with priority-drop + overload semantics.

    Returns
    -------
    bool
        ``True`` if the event was enqueued, ``False`` if it was discarded
        as droppable under queue pressure (caller may log/metricate).

    Raises
    ------
    WSOverload
        If a non-droppable event cannot be enqueued within
        ``overload_timeout`` seconds (plan §5 P1.4).
    """
    # Fast path: space available.
    try:
        q.put_nowait(event)
        return True
    except asyncio.QueueFull:
        pass

    # If the event itself is droppable, drop it silently.
    if is_droppable(event, droppable_prefix):
        logger.debug("dropping droppable event under pressure: type=%s", getattr(event, "type", "?"))
        return False

    # Try to make room by discarding one already-queued droppable event.
    if _discard_one_droppable(q, droppable_prefix):
        try:
            q.put_nowait(event)
            return True
        except asyncio.QueueFull:
            # Someone refilled between operations (shouldn't happen — we're
            # the only putter); fall through to the wait path.
            pass

    # Critical event, queue full of criticals. Wait for space, bounded by
    # the overload timeout.
    try:
        await asyncio.wait_for(q.put(event), timeout=overload_timeout)
        return True
    except asyncio.TimeoutError as exc:
        raise WSOverload(
            f"ws_out_q saturated > {overload_timeout:.1f}s; cannot enqueue "
            f"critical event type={getattr(event, 'type', '?')!r}"
        ) from exc


async def ws_sender_loop(
    ws: Any,
    ws_out_q: asyncio.Queue,
    *,
    on_overload: Callable[[], Awaitable[None]] | None = None,
    send_timeout: float = DEFAULT_SEND_TIMEOUT,
) -> None:
    """Drain ``ws_out_q`` and push each event to ``ws.send_json``.

    Parameters
    ----------
    ws:
        Any object exposing ``async def send_json(self, payload)`` (the
        FastAPI / Starlette :class:`WebSocket` does). The payload is
        :meth:`WSEvent.to_dict` output.
    on_overload:
        Async callback invoked when ``ws.send_json`` raises or exceeds
        ``send_timeout``. Implementation (in main.py / Dispatcher) is
        responsible for tearing the session down (emit error, export
        partial). The loop itself exits after invoking the callback.
    send_timeout:
        Per-send hard timeout. Plan §5 P1.4 implies the 5s budget is for
        the entire saturation episode; we apply it per-send to keep the
        loop responsive and because a single wedged send is the clearest
        "client gone" signal.

    Shutdown semantics
    ------------------
    The Dispatcher enqueues a ``None`` sentinel to signal "no more events";
    the loop drains any remaining events and exits cleanly. On overload
    the loop exits *without* draining — the partial-export path runs in
    the Dispatcher's ``finally`` and the WS connection is closed by the
    route handler.
    """
    while True:
        event = await ws_out_q.get()
        if event is None:
            # Sentinel: graceful shutdown. Drain any lingering items
            # synchronously (they're already in-memory) before exiting.
            while not ws_out_q.empty():
                tail = ws_out_q.get_nowait()
                if tail is None:
                    continue
                try:
                    payload = tail.to_dict()
                except Exception as exc:  # defensive: never crash the drain
                    logger.warning("dropping unserializable tail event: %s", exc)
                    continue
                try:
                    await asyncio.wait_for(ws.send_json(payload), timeout=send_timeout)
                except Exception as exc:
                    logger.warning("drain send failed: %s", exc)
                    break
            return

        try:
            payload = event.to_dict()
        except Exception as exc:
            logger.error("WSEvent.to_dict failed; dropping: %s", exc)
            continue

        try:
            await asyncio.wait_for(ws.send_json(payload), timeout=send_timeout)
        except asyncio.TimeoutError:
            logger.warning("ws send timed out > %.1fs; triggering overload", send_timeout)
            if on_overload is not None:
                try:
                    await on_overload()
                except Exception:
                    logger.exception("on_overload callback raised")
            return
        except Exception as exc:
            logger.warning("ws send failed: %s; triggering overload", exc)
            if on_overload is not None:
                try:
                    await on_overload()
                except Exception:
                    logger.exception("on_overload callback raised")
            return


__all__ = [
    "DEFAULT_WS_OUT_Q_MAXSIZE",
    "DEFAULT_OVERLOAD_TIMEOUT",
    "DEFAULT_SEND_TIMEOUT",
    "DROPPABLE_EVENT_PREFIX",
    "WSOverload",
    "is_droppable",
    "post_event",
    "ws_sender_loop",
]
