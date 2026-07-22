import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { renderHook, act } from '@testing-library/react'

import { useWebSocket } from './useWebSocket.js'

/**
 * Minimal MockWebSocket. jsdom does not provide a WebSocket implementation,
 * so we install this on global.WebSocket before each test.
 *
 * readyState values follow the spec: 0 CONNECTING, 1 OPEN, 3 CLOSED.
 */
function MockWebSocket(url) {
  this.url = url
  this.readyState = 0
  this.onopen = null
  this.onclose = null
  this.onmessage = null
  this.onerror = null
  this.sent = []
  this.closed = false
  MockWebSocket.instances.push(this)
}

MockWebSocket.instances = []

MockWebSocket.prototype.send = function (data) {
  this.sent.push(data)
}

MockWebSocket.prototype.close = function () {
  this.closed = true
  this.readyState = 3
  // Mirror browser behavior: onclose fires on transition to CLOSED.
  if (typeof this.onclose === 'function') this.onclose({ code: 1000, reason: 'mock' })
}

// Test helpers (not on the real WebSocket interface).
MockWebSocket.prototype._simulateOpen = function () {
  this.readyState = 1
  if (typeof this.onopen === 'function') this.onopen()
}

MockWebSocket.prototype._simulateMessage = function (payload) {
  var data = typeof payload === 'string' ? payload : JSON.stringify(payload)
  if (typeof this.onmessage === 'function') this.onmessage({ data: data })
}

MockWebSocket.prototype._simulateError = function () {
  if (typeof this.onerror === 'function') this.onerror({})
}

MockWebSocket.prototype._simulateRemoteClose = function () {
  this.readyState = 3
  if (typeof this.onclose === 'function') this.onclose({ code: 1006, reason: 'remote' })
}

beforeEach(function () {
  MockWebSocket.instances = []
  global.WebSocket = MockWebSocket
})

afterEach(function () {
  delete global.WebSocket
  vi.useRealTimers()
})

describe('useWebSocket - connection', function () {
  it('starts disconnected and does not open until connect() is called', function () {
    var result = renderHook(function () {
      return useWebSocket('ws://test.local')
    }).result
    expect(result.current.connected).toBe(false)
    expect(MockWebSocket.instances.length).toBe(0)
  })

  it('sets connected=true when the socket fires onopen', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    expect(MockWebSocket.instances.length).toBe(1)
    expect(result.current.connected).toBe(false)
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    expect(result.current.connected).toBe(true)
  })
})

describe('useWebSocket - send', function () {
  it('queues messages sent before open and flushes them on open', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result

    act(function () {
      result.current.connect()
    })
    // Pre-open send: should queue, return false.
    var preOpenOk
    act(function () {
      preOpenOk = result.current.send({ type: 'start_session', topic: 'x' })
    })
    expect(preOpenOk).toBe(false)
    expect(MockWebSocket.instances[0].sent.length).toBe(0)

    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    expect(MockWebSocket.instances[0].sent.length).toBe(1)
    var sent = JSON.parse(MockWebSocket.instances[0].sent[0])
    expect(sent.type).toBe('start_session')
    expect(sent.topic).toBe('x')
  })

  it('sends immediately when the socket is open and returns true', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })

    var ok
    act(function () {
      ok = result.current.send({ type: 'stop_session' })
    })
    expect(ok).toBe(true)
    expect(MockWebSocket.instances[0].sent.length).toBe(1)
    expect(JSON.parse(MockWebSocket.instances[0].sent[0]).type).toBe('stop_session')
  })

  it('queues an initialMessage passed to connect() and flushes on open', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect({ type: 'start_session', topic: 't', template: 'host_guest' })
    })
    expect(MockWebSocket.instances[0].sent.length).toBe(0)
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    expect(MockWebSocket.instances[0].sent.length).toBe(1)
    var sent = JSON.parse(MockWebSocket.instances[0].sent[0])
    expect(sent.type).toBe('start_session')
    expect(sent.template).toBe('host_guest')
  })
})

describe('useWebSocket - inbound event dispatch', function () {
  it('parses valid JSON and appends to events', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({ type: 'session_started', session_id: 's1', agents: [] })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'sentence',
        speaker: 'agent_a',
        segment_order: 0,
        text: 'hi',
      })
    })
    expect(result.current.events.length).toBe(2)
    expect(result.current.events[0].type).toBe('session_started')
    expect(result.current.events[1].speaker).toBe('agent_a')
    expect(result.current.events[1].text).toBe('hi')
  })

  it('sets an error and skips appending when the payload is invalid JSON', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage('{not json')
    })
    expect(result.current.events.length).toBe(0)
    expect(result.current.error).not.toBeNull()
    expect(result.current.error.message).toContain('JSON')
  })

  it('reset() clears events, error, and pending queue', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({ type: 'sentence', speaker: 'a', segment_order: 0, text: 'x' })
    })
    expect(result.current.events.length).toBe(1)
    act(function () {
      result.current.reset()
    })
    expect(result.current.events.length).toBe(0)
    expect(result.current.error).toBeNull()
  })
})

describe('useWebSocket - close', function () {
  it('close() marks manual close and does not reconnect', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    act(function () {
      result.current.close()
    })
    expect(result.current.connected).toBe(false)
    // Even if remote also fires onclose (mock close() does), no reconnect.
    expect(MockWebSocket.instances.length).toBe(1)
  })
})

describe('useWebSocket - exponential backoff reconnection', function () {
  it('reconnects at 1s, 2s, 4s after remote closes and gives up after 5 tries', function () {
    vi.useFakeTimers()
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result

    act(function () {
      result.current.connect()
    })
    expect(MockWebSocket.instances.length).toBe(1)
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })

    // Remote close -> schedule first reconnect at 2^0 * 1s = 1s
    act(function () {
      MockWebSocket.instances[0]._simulateRemoteClose()
    })
    expect(result.current.connected).toBe(false)

    // Advance 999ms: nothing yet.
    act(function () {
      vi.advanceTimersByTime(999)
    })
    expect(MockWebSocket.instances.length).toBe(1)

    // Advance the final 1ms -> new socket opens.
    act(function () {
      vi.advanceTimersByTime(1)
    })
    expect(MockWebSocket.instances.length).toBe(2)

    // Close the 2nd socket -> next retry at 2^1 * 1s = 2s
    act(function () {
      MockWebSocket.instances[1]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(1999)
    })
    expect(MockWebSocket.instances.length).toBe(2)
    act(function () {
      vi.advanceTimersByTime(1)
    })
    expect(MockWebSocket.instances.length).toBe(3)

    // 3rd close -> next retry at 2^2 * 1s = 4s
    act(function () {
      MockWebSocket.instances[2]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(4000)
    })
    expect(MockWebSocket.instances.length).toBe(4)

    // 4th close -> 8s
    act(function () {
      MockWebSocket.instances[3]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(8000)
    })
    expect(MockWebSocket.instances.length).toBe(5)

    // 5th close -> 16s
    act(function () {
      MockWebSocket.instances[4]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(16000)
    })
    expect(MockWebSocket.instances.length).toBe(6)

    // 6th close (5th retry already used at instance 6): max retries hit, no more.
    act(function () {
      MockWebSocket.instances[5]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(60000)
    })
    expect(MockWebSocket.instances.length).toBe(6)
    expect(result.current.error).not.toBeNull()
    expect(result.current.error.message).toContain('max retries')
  })
})

describe('useWebSocket - P3.3 session resume on reconnect', function () {
  it('sends a reconnect frame with session_id + last_event_seq on resume', function () {
    vi.useFakeTimers()
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result

    act(function () {
      result.current.connect({ type: 'start_session', topic: 't', template: 'host_guest' })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    // Server emits session_started (seq=0) + 3 sentences (seq 1,2,3).
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'session_started',
        session_id: 'sid-abc',
        event_seq: 0,
      })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'sentence', speaker: 'a', segment_order: 0, text: 'one', event_seq: 1,
      })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'sentence', speaker: 'a', segment_order: 1, text: 'two', event_seq: 2,
      })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'sentence', speaker: 'a', segment_order: 2, text: 'three', event_seq: 3,
      })
    })

    // Simulate remote close → first reconnect fires after 1s.
    act(function () {
      MockWebSocket.instances[0]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(1000)
    })
    expect(MockWebSocket.instances.length).toBe(2)
    // Open the new socket; onopen should send the reconnect frame.
    act(function () {
      MockWebSocket.instances[1]._simulateOpen()
    })
    expect(MockWebSocket.instances[1].sent.length).toBe(1)
    var sent = JSON.parse(MockWebSocket.instances[1].sent[0])
    expect(sent.type).toBe('reconnect')
    expect(sent.session_id).toBe('sid-abc')
    expect(sent.last_event_seq).toBe(3)
  })

  it('resets resume state on session_ended so next connect starts fresh', function () {
    var _renderHook = renderHook(function () {
      return useWebSocket('ws://test.local')
    })
    var result = _renderHook.result
    act(function () {
      result.current.connect({ type: 'start_session', topic: 't' })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateOpen()
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'session_started', session_id: 'sid-end', event_seq: 0,
      })
    })
    act(function () {
      MockWebSocket.instances[0]._simulateMessage({
        type: 'session_ended', session_id: 'sid-end', event_seq: 1,
      })
    })
    // After session_ended, a remote-close-triggered reconnect should NOT
    // send a reconnect frame (no session_id to resume). It falls back
    // to the plain connect path (no queued initial message either, so
    // nothing is sent).
    vi.useFakeTimers()
    act(function () {
      MockWebSocket.instances[0]._simulateRemoteClose()
    })
    act(function () {
      vi.advanceTimersByTime(1000)
    })
    expect(MockWebSocket.instances.length).toBe(2)
    act(function () {
      MockWebSocket.instances[1]._simulateOpen()
    })
    // No reconnect frame, no queued start_session (already consumed by
    // the first connect).
    expect(MockWebSocket.instances[1].sent.length).toBe(0)
  })
})
