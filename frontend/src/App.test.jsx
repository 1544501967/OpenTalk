import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor, fireEvent, act } from '@testing-library/react'

import App from './App.jsx'

/**
 * App-root tests for P3.1 template dropdown population.
 *
 * App is a default-exported root component (no props). It also renders
 * ProviderConfig which calls `fetch('/api/provider')` on mount, so each
 * test must install a working `global.fetch` stub. The template-fetch path
 * can additionally be overridden via `window.__TEMPLATES_FETCH__` to keep
 * template assertions decoupled from provider-config noise.
 */

function installGlobalFetch(handler) {
  var calls = []
  var impl = function (url, opts) {
    calls.push({ url: url, opts: opts })
    var entry = handler(url, opts)
    return Promise.resolve({
      ok: entry.ok !== false,
      status: entry.ok === false ? entry.status || 500 : 200,
      json: function () {
        return Promise.resolve(entry.body)
      },
    })
  }
  impl.calls = calls
  vi.stubGlobal('fetch', impl)
  return impl
}

function defaultProviderBody() {
  return { base_url: '', main_model: 'gpt-4o-mini', judge_model: 'gpt-4o-mini', key_set: false }
}

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete window.__TEMPLATES_FETCH__
})

describe('App template dropdown (P3.1)', function () {
  beforeEach(function () {
    cleanup()
    delete window.__TEMPLATES_FETCH__
  })

  it('renders the hardcoded fallback option before fetch resolves', function () {
    // Stub a fetch that never resolves so we can observe the initial state.
    installGlobalFetch(function () {
      return { body: defaultProviderBody() }
    })
    window.__TEMPLATES_FETCH__ = function () {
      return new Promise(function () {})
    }
    var container = render(React.createElement(App)).container
    var select = container.querySelector('[data-testid="template-select"]')
    expect(select).not.toBeNull()
    var optionValues = Array.prototype.map.call(select.options, function (o) {
      return o.value
    })
    // Hardcoded fallback: host_guest only.
    expect(optionValues).toEqual(['host_guest'])
  })

  it('populates the dropdown from GET /api/templates', async function () {
    var templatesPayload = {
      templates: [
        { id: 'host_guest', name: '主持人 × 嘉宾', description: '...' },
        { id: 'debate', name: '正反方辩论', description: '...' },
        { id: 'teacher_student', name: '师生问答', description: '...' },
        { id: 'casual_chat', name: '平辈闲聊', description: '...' },
      ],
    }
    installGlobalFetch(function (url) {
      if (String(url).indexOf('/api/templates') !== -1) {
        return { body: templatesPayload }
      }
      return { body: defaultProviderBody() }
    })
    var container = render(React.createElement(App)).container

    await waitFor(function () {
      var select = container.querySelector('[data-testid="template-select"]')
      var optionValues = Array.prototype.map.call(select.options, function (o) {
        return o.value
      })
      expect(optionValues).toEqual([
        'host_guest',
        'debate',
        'teacher_student',
        'casual_chat',
      ])
    })

    // First option's visible label should match the API name.
    var select = container.querySelector('[data-testid="template-select"]')
    expect(select.options[0].textContent).toBe('主持人 × 嘉宾')
    expect(select.options[1].textContent).toBe('正反方辩论')
  })

  it('falls back to hardcoded list when the API rejects', async function () {
    installGlobalFetch(function () {
      return { body: defaultProviderBody() }
    })
    window.__TEMPLATES_FETCH__ = function () {
      return Promise.reject(new Error('network down'))
    }
    var container = render(React.createElement(App)).container

    // After the rejection settles, the dropdown should still contain the
    // hardcoded host_guest option (graceful degradation).
    await waitFor(function () {
      var select = container.querySelector('[data-testid="template-select"]')
      var optionValues = Array.prototype.map.call(select.options, function (o) {
        return o.value
      })
      expect(optionValues).toEqual(['host_guest'])
    })
  })

  it('keeps the current selection if it is still present in the API response', async function () {
    var templatesPayload = {
      templates: [
        { id: 'host_guest', name: '主持人 × 嘉宾', description: '...' },
        { id: 'debate', name: '正反方辩论', description: '...' },
      ],
    }
    installGlobalFetch(function (url) {
      if (String(url).indexOf('/api/templates') !== -1) {
        return { body: templatesPayload }
      }
      return { body: defaultProviderBody() }
    })
    var container = render(React.createElement(App)).container

    await waitFor(function () {
      var select = container.querySelector('[data-testid="template-select"]')
      expect(select.options.length).toBe(2)
    })
    var select = container.querySelector('[data-testid="template-select"]')
    // Default selected template stays host_guest.
    expect(select.value).toBe('host_guest')
  })
})

/**
 * TTS synthesis (plan §12 R2 async job).
 *
 * These tests drive the WebSocket to a session_ended state, then exercise the
 * "合成语音" button: POST → job_id → poll GET /api/tts/jobs/{job_id} → done →
 * download. fetch is fully mocked (no real backend), and timers are faked so
 * the 2s poll interval is deterministic.
 */

function MockWebSocket(url) {
  this.url = url
  this.readyState = 0
  this.onopen = null
  this.onclose = null
  this.onmessage = null
  this.onerror = null
  this.sent = []
  MockWebSocket.instances.push(this)
}
MockWebSocket.instances = []
MockWebSocket.prototype.send = function (data) {
  this.sent.push(data)
}
MockWebSocket.prototype.close = function () {
  this.readyState = 3
  if (typeof this.onclose === 'function') this.onclose({ code: 1000, reason: 'mock' })
}
MockWebSocket.prototype._simulateOpen = function () {
  this.readyState = 1
  if (typeof this.onopen === 'function') this.onopen()
}
MockWebSocket.prototype._simulateMessage = function (payload) {
  var data = typeof payload === 'string' ? payload : JSON.stringify(payload)
  if (typeof this.onmessage === 'function') this.onmessage({ data: data })
}

// Build a stateful fetch mock that routes POST /api/tts/{sid}, GET
// /api/tts/jobs/{id} (returning pollResponses in order), and the mount-time
// /api/provider call. Returns the impl with a `calls` record for assertions.
function installTtsFetch(opts) {
  var calls = { postTts: [], getJob: [], other: [] }
  var pollIdx = 0
  var impl = function (url, callOpts) {
    var u = String(url)
    var method = (callOpts && callOpts.method) || 'GET'
    var isPostTts =
      method === 'POST' && u.indexOf('/api/tts/') === 0 && u.indexOf('/api/tts/jobs/') === -1
    var isGetJob = method === 'GET' && u.indexOf('/api/tts/jobs/') === 0
    if (isPostTts) {
      calls.postTts.push({ url: u, method: method })
      return Promise.resolve({
        ok: true,
        status: 202,
        json: function () {
          return Promise.resolve({ job_id: opts.jobId })
        },
      })
    }
    if (isGetJob) {
      var resp =
        opts.pollResponses[pollIdx] || {
          status: 'done',
          audio_url: '/api/tts/' + opts.sessionId + '/download',
        }
      calls.getJob.push({ url: u, idx: pollIdx, status: resp.status })
      pollIdx += 1
      return Promise.resolve({
        ok: true,
        status: 200,
        json: function () {
          return Promise.resolve(resp)
        },
      })
    }
    calls.other.push({ url: u, method: method })
    if (u.indexOf('/api/provider') === 0) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: function () {
          return Promise.resolve(defaultProviderBody())
        },
      })
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: function () {
        return Promise.resolve({})
      },
    })
  }
  impl.calls = calls
  vi.stubGlobal('fetch', impl)
  return impl
}

describe('App TTS synthesis (plan §12 R2)', function () {
  beforeEach(function () {
    MockWebSocket.instances = []
    global.WebSocket = MockWebSocket
    vi.useFakeTimers()
    // Templates are not relevant here; short-circuit the mount-time fetch.
    window.__TEMPLATES_FETCH__ = function () {
      return Promise.resolve({ templates: [] })
    }
  })

  afterEach(function () {
    vi.useRealTimers()
    delete global.WebSocket
  })

  // Drive the app from idle to a session_ended state so the TTS button is
  // rendered. Returns the underlying MockWebSocket for further simulation.
  function driveToSessionEnded(container, sid) {
    act(function () {
      fireEvent.change(container.querySelector('[data-testid="topic-input"]'), {
        target: { value: 'AI 话题' },
      })
    })
    act(function () {
      fireEvent.click(container.querySelector('[data-testid="start-button"]'))
    })
    var ws = MockWebSocket.instances[0]
    act(function () {
      ws._simulateOpen()
      ws._simulateMessage({ type: 'session_started', session_id: sid, agents: ['agent_a', 'agent_b'] })
      ws._simulateMessage({
        type: 'session_ended',
        session_id: sid,
        transcript_url: '/api/transcripts/' + sid + '.json',
      })
    })
    return ws
  }

  it('hides the synthesize button before the session ends and shows it after', function () {
    installTtsFetch({ sessionId: 's1', jobId: 'j1', pollResponses: [] })
    var container = render(React.createElement(App)).container
    expect(container.querySelector('[data-testid="tts-button"]')).toBeNull()

    driveToSessionEnded(container, 's1')

    var btn = container.querySelector('[data-testid="tts-button"]')
    expect(btn).not.toBeNull()
    expect(btn.disabled).toBe(false)
    expect(btn.textContent).toBe('合成语音')
  })

  it('POSTs the job, polls pending→done, triggers the wav download, and shows the silence banner', async function () {
    var clickSpy = vi.spyOn(HTMLElement.prototype, 'click')
    var fetchImpl = installTtsFetch({
      sessionId: 's1',
      jobId: 'job-42',
      pollResponses: [
        { status: 'pending' },
        { status: 'done', audio_url: '/api/tts/s1/download', warnings: ['high_silence_ratio'] },
      ],
    })
    var container = render(React.createElement(App)).container
    driveToSessionEnded(container, 's1')

    // Click → POST → immediate first poll → pending.
    await act(async function () {
      fireEvent.click(container.querySelector('[data-testid="tts-button"]'))
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(fetchImpl.calls.postTts.length).toBe(1)
    expect(fetchImpl.calls.postTts[0].url).toBe('/api/tts/s1')
    expect(fetchImpl.calls.getJob.length).toBe(1)
    var synBtn = container.querySelector('[data-testid="tts-button"]')
    expect(synBtn.textContent).toBe('合成中…')
    expect(synBtn.disabled).toBe(true)

    // Next poll at +2s → done → download + banner.
    await act(async function () {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(fetchImpl.calls.getJob.length).toBe(2)

    var link = container.querySelector('[data-testid="tts-download-link"]')
    expect(link).not.toBeNull()
    expect(link.getAttribute('href')).toBe('/api/tts/s1/download')
    expect(clickSpy).toHaveBeenCalled()

    var banner = container.querySelector('[data-testid="tts-warnings-banner"]')
    expect(banner).not.toBeNull()
    expect(banner.textContent).toContain('部分句段合成失败')
  })

  it('shows an error and re-enables the button when the job fails', async function () {
    var fetchImpl = installTtsFetch({
      sessionId: 's1',
      jobId: 'job-9',
      pollResponses: [{ status: 'failed' }],
    })
    var container = render(React.createElement(App)).container
    driveToSessionEnded(container, 's1')

    await act(async function () {
      fireEvent.click(container.querySelector('[data-testid="tts-button"]'))
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(fetchImpl.calls.getJob.length).toBe(1)

    var err = container.querySelector('[data-testid="tts-error"]')
    expect(err).not.toBeNull()
    expect(err.textContent).toContain('语音合成失败')
    var btn = container.querySelector('[data-testid="tts-button"]')
    expect(btn.disabled).toBe(false)
    expect(btn.textContent).toBe('合成语音')
  })
})

/**
 * P3.3: top-level 对话/历史 tab toggle mounts HistoryPanel on demand.
 *
 * App defaults to 'chat', so the HistoryPanel (and its /api/sessions fetch)
 * only appear after clicking 历史. fetch is fully mocked.
 */
describe('App history tab (P3.3)', function () {
  afterEach(function () {
    cleanup()
    vi.unstubAllGlobals()
    delete window.__TEMPLATES_FETCH__
  })

  it('mounts in chat view and reveals HistoryPanel only after clicking 历史', async function () {
    var sessionsCalls = 0
    installGlobalFetch(function (url) {
      var u = String(url)
      if (u.indexOf('/api/sessions') === 0) {
        sessionsCalls += 1
        return { body: { sessions: [], total: 0 } }
      }
      return { body: defaultProviderBody() }
    })
    window.__TEMPLATES_FETCH__ = function () {
      return Promise.resolve({ templates: [] })
    }
    var container = render(React.createElement(App)).container

    // Default chat view: no history panel, no sessions fetch yet.
    expect(container.querySelector('[data-testid="history-panel"]')).toBeNull()
    expect(sessionsCalls).toBe(0)

    act(function () {
      fireEvent.click(container.querySelector('[data-testid="tab-history"]'))
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="history-panel"]')).not.toBeNull()
    })
    expect(sessionsCalls).toBeGreaterThan(0)

    // Switching back to chat unmounts the panel.
    act(function () {
      fireEvent.click(container.querySelector('[data-testid="tab-chat"]'))
    })
    expect(container.querySelector('[data-testid="history-panel"]')).toBeNull()
  })
})
