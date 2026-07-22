import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * WebSocket hook for OpenTalk dialogue sessions.
 *
 * Plan §4.3 protocol contract:
 *   client -> server: start_session / reconnect / stop_session / update_config
 *   server -> client: session_started / turn_started / sentence /
 *                     interruption / turn_ended / session_ended / error / warning
 *
 * Features:
 *   - Connects to `/ws/session` (vite proxy forwards to backend 8000).
 *   - Queues messages sent while the socket is still opening.
 *   - Auto-reconnect with exponential backoff (1s, 2s, 4s, 8s, 16s), max 5 tries.
 *   - P3.3 resume: tracks the live session_id + highest event_seq seen; on
 *     reconnect, sends a `reconnect` frame carrying both so the backend can
 *     replay the events the client missed while disconnected.
 *   - Exposes { connected, events, error, send, connect, close, reset }.
 *
 * Connection lifecycle is opt-in: the socket is not opened until `connect()`
 * is called. This lets the caller bundle an initial `start_session` payload
 * with the open, and avoids spurious connections during tests / SSR.
 */

var MAX_RETRIES = 5
var OPEN = 1 // WebSocket readyState: OPEN

function buildUrl(explicit) {
  if (explicit) return explicit
  if (typeof window === 'undefined') return null
  var proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return proto + '//' + window.location.host + '/ws/session'
}

function errMsg(e, fallback) {
  if (e && e.message) return fallback + ': ' + e.message
  return fallback
}

export function useWebSocket(url) {
  var _useState = useState(false)
  var connected = _useState[0]
  var setConnected = _useState[1]

  var _useState2 = useState([])
  var events = _useState2[0]
  var setEvents = _useState2[1]

  var _useState3 = useState(null)
  var error = _useState3[0]
  var setError = _useState3[1]

  var wsRef = useRef(null)
  var retriesRef = useRef(0)
  var reconnectTimerRef = useRef(null)
  var manuallyClosedRef = useRef(true)
  var pendingRef = useRef([])
  // P3.3 resume: the live session id (captured from session_started) and
  // the highest event_seq we've successfully received. Both are sent on
  // reconnect so the backend replays the gap.
  var sessionIdRef = useRef(null)
  var lastEventSeqRef = useRef(-1)

  function flushPending(ws) {
    while (pendingRef.current.length > 0) {
      var msg = pendingRef.current.shift()
      try {
        ws.send(typeof msg === 'string' ? msg : JSON.stringify(msg))
      } catch (e) {
        setError({ message: errMsg(e, 'Send failed') })
      }
    }
  }

  function handleMessage(msg) {
    var data
    try {
      data = JSON.parse(typeof msg.data === 'string' ? msg.data : String(msg.data))
    } catch (e) {
      setError({ message: 'Invalid JSON from server' })
      return
    }
    // P3.3 resume: capture session_id + highest event_seq so the
    // reconnect handshake knows what to ask the server to replay.
    // session_ended clears session state so the next connect starts a
    // fresh session instead of replaying a finalized transcript.
    if (data && data.type === 'session_started' && data.session_id) {
      sessionIdRef.current = data.session_id
    }
    if (data && typeof data.event_seq === 'number' && data.event_seq > lastEventSeqRef.current) {
      lastEventSeqRef.current = data.event_seq
    }
    if (data && data.type === 'session_ended') {
      sessionIdRef.current = null
      lastEventSeqRef.current = -1
    }
    setEvents(function (prev) {
      return prev.concat([data])
    })
  }

  // openSocket(isReconnect): when isReconnect is true the open handler
  // sends a reconnect frame carrying the last-known session_id +
  // event_seq instead of flushing the queued start_session payload.
  function openSocket(isReconnect) {
    var fullUrl = buildUrl(url)
    if (!fullUrl) {
      setError({ message: 'No WebSocket URL available' })
      return
    }
    var ws
    try {
      ws = new WebSocket(fullUrl)
    } catch (e) {
      setError({ message: errMsg(e, 'WebSocket construction failed') })
      return
    }
    wsRef.current = ws

    ws.onopen = function () {
      retriesRef.current = 0
      setConnected(true)
      setError(null)
      // P3.3 resume: if we have a live session_id, send a reconnect
      // frame so the backend replays missing events. Otherwise flush
      // the queued start_session (or whatever else was pending) as
      // before — preserves pre-P3.3 behavior for sessions that never
      // saw a session_started event (e.g. the very first connect).
      if (isReconnect && sessionIdRef.current) {
        var reconnectFrame = {
          type: 'reconnect',
          session_id: sessionIdRef.current,
          last_event_seq: lastEventSeqRef.current,
        }
        try {
          ws.send(JSON.stringify(reconnectFrame))
        } catch (e) {
          setError({ message: errMsg(e, 'Reconnect send failed') })
        }
        return
      }
      flushPending(ws)
    }
    ws.onclose = function () {
      setConnected(false)
      wsRef.current = null
      if (manuallyClosedRef.current) return
      scheduleReconnect()
    }
    ws.onerror = function () {
      setError({ message: 'WebSocket connection error' })
    }
    ws.onmessage = handleMessage
  }

  function scheduleReconnect() {
    if (retriesRef.current >= MAX_RETRIES) {
      setError({
        message: 'Reconnect failed: max retries (' + MAX_RETRIES + ') exceeded',
      })
      return
    }
    var delay = Math.pow(2, retriesRef.current) * 1000 // 1s, 2s, 4s, 8s, 16s
    retriesRef.current += 1
    reconnectTimerRef.current = setTimeout(function () {
      reconnectTimerRef.current = null
      // P3.3 resume: only attempt a session-resume reconnect if we
      // actually have a session_id to resume. Otherwise fall back to a
      // plain reconnect (which will re-flush the initial start_session
      // frame — preserving pre-P3.3 behavior for clients that never
      // started a session).
      openSocket(!!sessionIdRef.current)
    }, delay)
  }

  var connect = useCallback(function (initialMessage) {
    // Tear down any existing socket cleanly before opening a fresh one.
    if (wsRef.current) {
      try {
        wsRef.current.onclose = null
        wsRef.current.close()
      } catch (_) {
        /* ignore */
      }
      wsRef.current = null
    }
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
    manuallyClosedRef.current = false
    // P3.3 resume: a fresh connect() resets resume state so the next
    // session does not pick up a stale session_id.
    sessionIdRef.current = null
    lastEventSeqRef.current = -1
    if (initialMessage) {
      pendingRef.current.push(initialMessage)
    }
    openSocket(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [url])

  var send = useCallback(function (msg) {
    if (wsRef.current && wsRef.current.readyState === OPEN) {
      try {
        wsRef.current.send(JSON.stringify(msg))
        return true
      } catch (e) {
        setError({ message: errMsg(e, 'Send failed') })
        return false
      }
    }
    // Queue until the socket opens; flushPending drains on open.
    pendingRef.current.push(msg)
    return false
  }, [])

  var close = useCallback(function () {
    manuallyClosedRef.current = true
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
    if (wsRef.current) {
      try {
        wsRef.current.onclose = null
        wsRef.current.close()
      } catch (_) {
        /* ignore */
      }
      wsRef.current = null
    }
    setConnected(false)
  }, [])

  var reset = useCallback(function () {
    setEvents([])
    setError(null)
    retriesRef.current = 0
    pendingRef.current = []
    sessionIdRef.current = null
    lastEventSeqRef.current = -1
  }, [])

  useEffect(function () {
    return function () {
      manuallyClosedRef.current = true
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current)
      if (wsRef.current) {
        try {
          wsRef.current.onclose = null
          wsRef.current.close()
        } catch (_) {
          /* ignore */
        }
      }
    }
  }, [])

  return { connected: connected, events: events, error: error, send: send, connect: connect, close: close, reset: reset }
}
