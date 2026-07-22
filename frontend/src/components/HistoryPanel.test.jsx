import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor, fireEvent, act } from '@testing-library/react'

import HistoryPanel, {
  transcriptToEvents,
  formatDuration,
  formatDate,
} from './HistoryPanel.jsx'

/**
 * HistoryPanel tests (plan §12 R3).
 *
 * fetch is fully mocked (no real backend), mirroring the App.test.jsx pattern.
 * The installFetch helper routes list / detail / delete calls and records
 * every URL so assertions can inspect query params and call counts.
 */

var LIST_SESSIONS = {
  sessions: [
    {
      session_id: 's1',
      topic: 'AI 会取代程序员吗',
      template: 'host_guest',
      created_at: '2026-07-20T10:00:00Z',
      duration_seconds: 75,
      segment_count: 6,
      interruption_count: 2,
      has_audio: true,
    },
    {
      session_id: 's2',
      topic: '量子计算的前景',
      template: 'debate',
      created_at: '2026-07-21T11:00:00Z',
      duration_seconds: 120,
      segment_count: 10,
      interruption_count: 0,
      has_audio: false,
    },
  ],
  total: 2,
}

var DETAIL_S1 = {
  session_id: 's1',
  topic: 'AI 会取代程序员吗',
  template: 'host_guest',
  created_at: '2026-07-20T10:00:00Z',
  duration_seconds: 75,
  transcript: {
    messages: [
      { speaker: 'agent_a', segments: [{ text: '大家好。' }, { text: '今天聊 AI。' }] },
      { speaker: 'agent_b', text: '我有不同看法。' },
    ],
    interruptions: [{ by: 'agent_b', target: 'agent_a', reason: 'eager_to_answer' }],
    agents: ['agent_a', 'agent_b'],
  },
  audio_url: '/api/sessions/s1/audio',
}

var DETAIL_S2 = {
  session_id: 's2',
  topic: '量子计算的前景',
  template: 'debate',
  created_at: '2026-07-21T11:00:00Z',
  duration_seconds: 120,
  transcript: {
    messages: [{ speaker: 'agent_a', text: '量子计算很有潜力。' }],
    interruptions: [],
    agents: ['agent_a', 'agent_b'],
  },
  audio_url: null,
}

/**
 * Build a stateful fetch mock. `routes` is optional:
 *   list(url)    → { sessions, total } | { error: true }
 *   detail(id)   → detail payload | { error: true }
 * Returns the impl with a `.calls` record:
 *   { list: [...], detail: { id: count }, deleteR: [...], other: [...] }
 */
function installFetch(routes) {
  routes = routes || {}
  var calls = { list: [], detail: {}, deleteR: [], other: [] }
  var impl = function (url, opts) {
    var u = String(url)
    var method = (opts && opts.method) || 'GET'
    // Detail (must be checked before the list route — both start with /api/sessions).
    if (method === 'GET' && u.indexOf('/api/sessions/') === 0) {
      var id = u.replace('/api/sessions/', '').split('?')[0]
      calls.detail[id] = (calls.detail[id] || 0) + 1
      var det = routes.detail ? routes.detail(id) : null
      if (det && det.error) {
        return Promise.resolve({
          ok: false,
          status: 500,
          json: function () {
            return Promise.resolve({})
          },
        })
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: function () {
          return Promise.resolve(det || {})
        },
      })
    }
    // List.
    if (method === 'GET' && u.indexOf('/api/sessions') === 0) {
      calls.list.push({ url: u, method: method })
      var listResp = routes.list ? routes.list(u) : { sessions: [], total: 0 }
      if (listResp && listResp.error) {
        return Promise.resolve({
          ok: false,
          status: 500,
          json: function () {
            return Promise.resolve({})
          },
        })
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: function () {
          return Promise.resolve(listResp)
        },
      })
    }
    // Delete.
    if (method === 'DELETE' && u.indexOf('/api/sessions/') === 0) {
      var did = u.replace('/api/sessions/', '')
      calls.deleteR.push({ url: u, id: did })
      return Promise.resolve({
        ok: true,
        status: 200,
        json: function () {
          return Promise.resolve({ ok: true })
        },
      })
    }
    calls.other.push({ url: u, method: method })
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

beforeEach(function () {
  // jsdom leaves window.confirm unimplemented; default to "confirm" so delete
  // tests can opt out by reassigning per-test.
  window.confirm = function () {
    return true
  }
})

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete window.confirm
})

describe('transcriptToEvents', function () {
  it('flattens a flat-text message into one sentence event', function () {
    var ev = transcriptToEvents({ messages: [{ speaker: 'agent_a', text: '你好。' }] })
    expect(ev).toEqual([{ type: 'sentence', speaker: 'agent_a', text: '你好。' }])
  })

  it('expands a segments array into ordered sentence events', function () {
    var ev = transcriptToEvents({
      messages: [{ speaker: 'agent_a', segments: [{ text: '一。' }, { text: '二。' }] }],
    })
    expect(ev.length).toBe(2)
    expect(ev[0].segment_order).toBe(0)
    expect(ev[0].text).toBe('一。')
    expect(ev[1].segment_order).toBe(1)
    expect(ev[1].speaker).toBe('agent_a')
  })

  it('accepts plain-string segments', function () {
    var ev = transcriptToEvents({
      messages: [{ speaker: 'agent_a', segments: ['一句话。'] }],
    })
    expect(ev.length).toBe(1)
    expect(ev[0].text).toBe('一句话。')
  })

  it('maps interruption entries to interruption events', function () {
    var ev = transcriptToEvents({
      messages: [],
      interruptions: [{ by: 'agent_b', target: 'agent_a', reason: 'eager_to_answer' }],
    })
    expect(ev.length).toBe(1)
    expect(ev[0].type).toBe('interruption')
    expect(ev[0].by).toBe('agent_b')
    expect(ev[0].target).toBe('agent_a')
    expect(ev[0].reason).toBe('eager_to_answer')
  })

  it('returns an empty array for null / malformed transcripts', function () {
    expect(transcriptToEvents(null)).toEqual([])
    expect(transcriptToEvents({})).toEqual([])
    expect(transcriptToEvents({ messages: 'nope' })).toEqual([])
  })
})

describe('formatDuration / formatDate', function () {
  it('formats seconds as M:SS', function () {
    expect(formatDuration(75)).toBe('1:15')
    expect(formatDuration(0)).toBe('0:00')
    expect(formatDuration(7)).toBe('0:07')
  })

  it('defends against bad input', function () {
    expect(formatDuration(undefined)).toBe('0:00')
    expect(formatDuration(NaN)).toBe('0:00')
  })

  it('formats ISO timestamps and falls back to the raw value', function () {
    expect(formatDate('')).toBe('—')
    expect(formatDate('not-a-date')).toBe('not-a-date')
    expect(typeof formatDate('2026-07-20T10:00:00Z')).toBe('string')
  })
})

describe('HistoryPanel list', function () {
  it('renders sessions from GET /api/sessions', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container

    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    // Topic text is rendered.
    expect(container.textContent).toContain('AI 会取代程序员吗')
    expect(container.textContent).toContain('量子计算的前景')
    // Total count is surfaced.
    expect(container.textContent).toContain('共 2 条')
    // Audio marker only on the session with audio.
    var s1 = container.querySelector('[data-session-id="s1"]')
    var s2 = container.querySelector('[data-session-id="s2"]')
    expect(s1.textContent).toContain('[有语音]')
    expect(s2.textContent).not.toContain('[有语音]')

    expect(impl.calls.list.length).toBe(1)
    expect(impl.calls.list[0].url.indexOf('/api/sessions')).toBe(0)
  })

  it('shows the empty state when there are no sessions', async function () {
    installFetch({ list: function () {
      return { sessions: [], total: 0 }
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelector('[data-testid="history-empty"]')).not.toBeNull()
    })
    expect(container.querySelector('[data-testid="history-empty"]').textContent).toContain(
      '暂无历史会话',
    )
    expect(container.querySelector('[data-testid="history-item"]')).toBeNull()
  })

  it('surfaces a load error', async function () {
    installFetch({ list: function () {
      return { error: true }
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.textContent).toContain('GET /api/sessions failed')
    })
  })
})

describe('HistoryPanel search & filter', function () {
  it('sends the q param when the search is submitted', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.change(container.querySelector('[data-testid="history-search-input"]'), {
        target: { value: '量子' },
      })
    })
    act(function () {
      fireEvent.click(container.querySelector('[data-testid="history-search-button"]'))
    })

    await waitFor(function () {
      var last = impl.calls.list[impl.calls.list.length - 1]
      expect(last.url.indexOf('q=' + encodeURIComponent('量子'))).not.toBe(-1)
    })
  })

  it('submits the search on Enter', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.change(container.querySelector('[data-testid="history-search-input"]'), {
        target: { value: 'AI' },
      })
    })
    act(function () {
      fireEvent.keyDown(container.querySelector('[data-testid="history-search-input"]'), {
        key: 'Enter',
      })
    })

    await waitFor(function () {
      var last = impl.calls.list[impl.calls.list.length - 1]
      expect(last.url.indexOf('q=' + encodeURIComponent('AI'))).not.toBe(-1)
    })
  })

  it('sends the template param when a filter is chosen', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.change(container.querySelector('[data-testid="history-template-filter"]'), {
        target: { value: 'debate' },
      })
    })

    await waitFor(function () {
      var last = impl.calls.list[impl.calls.list.length - 1]
      expect(last.url.indexOf('template=debate')).not.toBe(-1)
    })
  })

  it('does not send the template param for the 全部 option', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container
    // First non-empty list call (mount).
    await waitFor(function () {
      expect(impl.calls.list.length).toBe(1)
    })
    expect(impl.calls.list[0].url.indexOf('template=')).toBe(-1)
  })

  it('re-fetches when the refresh button is clicked', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(impl.calls.list.length).toBe(1)
    })

    act(function () {
      fireEvent.click(container.querySelector('[data-testid="history-refresh-button"]'))
    })
    await waitFor(function () {
      expect(impl.calls.list.length).toBe(2)
    })
  })
})

describe('HistoryPanel detail', function () {
  it('expands a row, fetches the detail, and renders the transcript + audio', async function () {
    installFetch({
      list: function () {
        return LIST_SESSIONS
      },
      detail: function (id) {
        return id === 's1' ? DETAIL_S1 : DETAIL_S2
      },
    })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    // Click the row's topic label (inside the clickable row) to expand.
    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s1"] [data-testid="history-item-topic"]'),
      )
    })

    await waitFor(function () {
      expect(container.querySelector('[data-session-id="s1"] [data-testid="history-detail"]')).not.toBeNull()
    })

    var detail = container.querySelector('[data-session-id="s1"] [data-testid="history-detail"]')
    // Both segments and the flat-text message rendered via DialogueStream.
    expect(detail.querySelectorAll('[data-kind="sentence"]').length).toBe(3)
    expect(detail.textContent).toContain('大家好。')
    expect(detail.textContent).toContain('我有不同看法。')
    // The interruption is rendered as a divider.
    expect(detail.querySelector('[data-kind="interruption"]')).not.toBeNull()

    // Audio player + download link are present for s1.
    expect(detail.querySelector('[data-testid="session-audio"]')).not.toBeNull()
    expect(detail.querySelector('[data-testid="session-audio-download"]')).not.toBeNull()
    expect(detail.querySelector('[data-testid="session-audio"]').getAttribute('src')).toBe(
      '/api/sessions/s1/audio',
    )
  })

  it('omits the audio player when the session has no audio', async function () {
    installFetch({
      list: function () {
        return LIST_SESSIONS
      },
      detail: function (id) {
        return id === 's1' ? DETAIL_S1 : DETAIL_S2
      },
    })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s2"] [data-testid="history-item-topic"]'),
      )
    })

    await waitFor(function () {
      expect(container.querySelector('[data-session-id="s2"] [data-testid="history-detail"]')).not.toBeNull()
    })
    var detail = container.querySelector('[data-session-id="s2"] [data-testid="history-detail"]')
    expect(detail.querySelector('[data-testid="session-audio"]')).toBeNull()
    expect(detail.querySelector('[data-testid="session-audio-download"]')).toBeNull()
    // Transcript still rendered.
    expect(detail.textContent).toContain('量子计算很有潜力。')
  })

  it('collapses the detail on a second click', async function () {
    installFetch({
      list: function () {
        return LIST_SESSIONS
      },
      detail: function (id) {
        return id === 's1' ? DETAIL_S1 : DETAIL_S2
      },
    })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s1"] [data-testid="history-item-topic"]'),
      )
    })
    await waitFor(function () {
      expect(container.querySelector('[data-session-id="s1"] [data-testid="history-detail"]')).not.toBeNull()
    })

    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s1"] [data-testid="history-item-topic"]'),
      )
    })
    expect(container.querySelector('[data-session-id="s1"] [data-testid="history-detail"]')).toBeNull()
  })
})

describe('HistoryPanel delete', function () {
  it('DELETEs the session and removes it from the list on confirm', async function () {
    var impl = installFetch({
      list: function () {
        return LIST_SESSIONS
      },
      detail: function (id) {
        return id === 's1' ? DETAIL_S1 : DETAIL_S2
      },
    })
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s1"] [data-testid="history-delete-button"]'),
      )
    })

    await waitFor(function () {
      expect(impl.calls.deleteR.length).toBe(1)
    })
    expect(impl.calls.deleteR[0].id).toBe('s1')

    await waitFor(function () {
      expect(container.querySelector('[data-session-id="s1"]')).toBeNull()
    })
    // The other session remains.
    expect(container.querySelector('[data-session-id="s2"]')).not.toBeNull()
    // Total count updated.
    expect(container.textContent).toContain('共 1 条')
  })

  it('does not DELETE when the confirm is cancelled', async function () {
    var impl = installFetch({ list: function () {
      return LIST_SESSIONS
    } })
    window.confirm = function () {
      return false
    }
    var container = render(React.createElement(HistoryPanel)).container
    await waitFor(function () {
      expect(container.querySelectorAll('[data-testid="history-item"]').length).toBe(2)
    })

    act(function () {
      fireEvent.click(
        container.querySelector('[data-session-id="s1"] [data-testid="history-delete-button"]'),
      )
    })

    // Give the (absent) fetch a tick; no delete call should happen.
    await new Promise(function (r) {
      setTimeout(r, 0)
    })
    expect(impl.calls.deleteR.length).toBe(0)
    expect(container.querySelector('[data-session-id="s1"]')).not.toBeNull()
  })
})
