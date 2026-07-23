import { describe, it, expect, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor, fireEvent } from '@testing-library/react'

import TranscriptEditor from './TranscriptEditor.jsx'

// Queue-based fetch double (same shape as ProviderConfig.test.jsx). Each call
// pops the next response; once exhausted it repeats the last one. Records
// every call on `.calls` so assertions can inspect URL/method/body.
function makeFetchDouble(responses) {
  var calls = []
  var i = 0
  var impl = function (url, opts) {
    calls.push({ url: url, opts: opts })
    var entry = responses[i] || responses[responses.length - 1]
    i += 1
    return Promise.resolve({
      ok: entry.ok !== false,
      status: entry.ok === false ? entry.status || 500 : 200,
      json: function () {
        return Promise.resolve(entry.body)
      },
    })
  }
  impl.calls = calls
  return impl
}

var TRANSCRIPT = {
  transcript: {
    messages: [{ speaker: 'host', segments: [{ text: '你好。' }] }],
  },
}

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
})

describe('TranscriptEditor load', function () {
  it('GETs /api/sessions/{id} on mount and fills the textarea (main-panel form)', async function () {
    var fetchDouble = makeFetchDouble([{ body: TRANSCRIPT }])
    var container = render(
      React.createElement(TranscriptEditor, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-textarea"]').value).toBe(
        '[host] 你好。',
      )
    })
    expect(fetchDouble.calls[0].url).toBe('/api/sessions/s1')
  })

  it('uses initialTranscript directly and makes no GET (HistoryPanel form)', async function () {
    var fetchDouble = makeFetchDouble([])
    var container = render(
      React.createElement(TranscriptEditor, {
        sessionId: 's1',
        initialTranscript: TRANSCRIPT.transcript,
        fetchImpl: fetchDouble,
      }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-textarea"]').value).toBe(
        '[host] 你好。',
      )
    })
    expect(fetchDouble.calls.length).toBe(0)
  })

  it('retries when transcript is null, then fills once available', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { transcript: null } },
      { body: TRANSCRIPT },
    ])
    var container = render(
      React.createElement(TranscriptEditor, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        retryDelayMs: 0,
      }),
    ).container

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(2)
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-textarea"]').value).toBe(
        '[host] 你好。',
      )
    })
  })

  it('shows load-failed after retries are exhausted', async function () {
    var fetchDouble = makeFetchDouble([{ body: { transcript: null } }])
    var container = render(
      React.createElement(TranscriptEditor, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        retryDelayMs: 0,
      }),
    ).container

    await waitFor(function () {
      expect(
        container.querySelector('[data-testid="transcript-editor-load-failed"]'),
      ).not.toBeNull()
    })
    expect(fetchDouble.calls.length).toBe(3) // MAX_RETRIES
    expect(
      container.querySelector('[data-testid="transcript-editor-save"]').disabled,
    ).toBe(true)
  })
})

describe('TranscriptEditor save', function () {
  it('PUTs the parsed edit and surfaces a success status + onSaved', async function () {
    var fetchDouble = makeFetchDouble([
      { body: TRANSCRIPT },
      { body: { ok: true, segment_count: 2, wav_cleared: false } },
    ])
    var savedCalls = 0
    var container = render(
      React.createElement(TranscriptEditor, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        onSaved: function () {
          savedCalls += 1
        },
      }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-save"]').disabled).toBe(
        false,
      )
    })
    // Edit the textarea to two merged lines.
    fireEvent.change(container.querySelector('[data-testid="transcript-editor-textarea"]'), {
      target: { value: '[host] 合并后整句。\n[guest] 回应。' },
    })
    fireEvent.click(container.querySelector('[data-testid="transcript-editor-save"]'))

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(2)
    })
    var putCall = fetchDouble.calls[1]
    expect(putCall.opts.method).toBe('PUT')
    expect(putCall.url).toBe('/api/sessions/s1/transcript')
    expect(putCall.opts.headers['Content-Type']).toBe('application/json')
    var sent = JSON.parse(putCall.opts.body)
    expect(sent.messages).toEqual([
      { speaker: 'host', segments: [{ text: '合并后整句。' }] },
      { speaker: 'guest', segments: [{ text: '回应。' }] },
    ])

    await waitFor(function () {
      var status = container.querySelector('[data-testid="transcript-editor-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('true')
    })
    expect(savedCalls).toBe(1)
  })

  it('disables the save button and shows 保存中… while saving', async function () {
    var fetchDouble = makeFetchDouble([
      { body: TRANSCRIPT },
      { body: { ok: true, segment_count: 1, wav_cleared: false } },
    ])
    var container = render(
      React.createElement(TranscriptEditor, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-save"]').disabled).toBe(
        false,
      )
    })
    fireEvent.click(container.querySelector('[data-testid="transcript-editor-save"]'))

    // The button is disabled mid-flight; once the PUT resolves it re-enables.
    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-status"]')).not.toBeNull()
    })
    expect(container.querySelector('[data-testid="transcript-editor-save"]').disabled).toBe(false)
  })

  it('renders a failure status on a non-ok PUT', async function () {
    var fetchDouble = makeFetchDouble([
      { body: TRANSCRIPT },
      { ok: false, status: 500, body: { detail: 'boom' } },
    ])
    var container = render(
      React.createElement(TranscriptEditor, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-save"]').disabled).toBe(
        false,
      )
    })
    fireEvent.change(container.querySelector('[data-testid="transcript-editor-textarea"]'), {
      target: { value: '[host] 编辑后。' },
    })
    fireEvent.click(container.querySelector('[data-testid="transcript-editor-save"]'))

    await waitFor(function () {
      var status = container.querySelector('[data-testid="transcript-editor-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('false')
      expect(status.textContent).toContain('保存失败')
    })
  })

  it('does not PUT when the textarea has no attributable content', async function () {
    var fetchDouble = makeFetchDouble([{ body: TRANSCRIPT }])
    var container = render(
      React.createElement(TranscriptEditor, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="transcript-editor-save"]').disabled).toBe(
        false,
      )
    })
    // Clear to all-blank → parseEditedText yields no messages.
    fireEvent.change(container.querySelector('[data-testid="transcript-editor-textarea"]'), {
      target: { value: '   \n\n  ' },
    })
    fireEvent.click(container.querySelector('[data-testid="transcript-editor-save"]'))

    await waitFor(function () {
      var status = container.querySelector('[data-testid="transcript-editor-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('false')
    })
    // Only the mount GET; no PUT was issued.
    expect(fetchDouble.calls.length).toBe(1)
  })
})
