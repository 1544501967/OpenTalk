import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * WebSocket hook for OpenTalk dialogue sessions.
 *
 * Plan §4.3 protocol contract:
 *   client -> server: start_session / stop_session / update_config
 *   server -> client: session_started / turn_started / sentence /
 *                     interruption / turn_ended / session_ended / error
 *
 * Features:
 *   - Connects to `/ws/session` (vite proxy forwards to backend 8000).
 *   - Queues messages sent while the socket is still opening.
 *   - Auto-reconnect with exponential backoff (1s, 2s, 4s, 8s, 16s), max 5 tries.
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
    setEvents(function (prev) {
      return prev.concat([data])
    })
  }

  // openSocket is a non-closure-bound function reading latest refs.
  function openSocket() {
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
      openSocket()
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
    if (initialMessage) {
      pendingRef.current.push(initialMessage)
    }
    openSocket()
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
