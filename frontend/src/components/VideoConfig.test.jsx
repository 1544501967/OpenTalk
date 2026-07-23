import { describe, it, expect, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor, fireEvent } from '@testing-library/react'

import VideoConfig from './VideoConfig.jsx'

// Queue-based fetch double. POST returns job_id; subsequent GET polls return
// the queued responses in order.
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

var FAKE_FILE = new File(['cover-bytes'], 'cover.png', { type: 'image/png' })

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
})

describe('VideoConfig generate', function () {
  it('POSTs multipart then polls until done and shows player + download', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { job_id: 'j1', status: 'pending' } },
      { body: { status: 'done', video_url: '/api/video/s1/download?size=9:16' } },
    ])
    var container = render(
      React.createElement(VideoConfig, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        pollIntervalMs: 0,
      }),
    ).container

    // Upload a cover → button enables.
    fireEvent.change(container.querySelector('[data-testid="video-cover"]'), {
      target: { files: [FAKE_FILE] },
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="video-generate"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="video-generate"]'))

    // POST issued with multipart FormData body.
    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(1)
    })
    var post = fetchDouble.calls[0]
    expect(post.url).toBe('/api/video/s1')
    expect(post.opts.method).toBe('POST')
    expect(post.opts.body instanceof FormData).toBe(true)

    // Polled to done → player + download link rendered.
    await waitFor(function () {
      expect(container.querySelector('[data-testid="video-player"]')).not.toBeNull()
    })
    expect(container.querySelector('[data-testid="video-download"]').href).toContain(
      '/api/video/s1/download',
    )
  })

  it('disables the generate button until a cover is selected', function () {
    var fetchDouble = makeFetchDouble([])
    var container = render(
      React.createElement(VideoConfig, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container
    expect(container.querySelector('[data-testid="video-generate"]').disabled).toBe(true)
  })

  it('surfaces a failure status when POST is non-ok', async function () {
    var fetchDouble = makeFetchDouble([{ ok: false, status: 500, body: {} }])
    var container = render(
      React.createElement(VideoConfig, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        pollIntervalMs: 0,
      }),
    ).container
    fireEvent.change(container.querySelector('[data-testid="video-cover"]'), {
      target: { files: [FAKE_FILE] },
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="video-generate"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="video-generate"]'))
    await waitFor(function () {
      var status = container.querySelector('[data-testid="video-status"]')
      expect(status).not.toBeNull()
      expect(status.textContent).toContain('渲染失败')
    })
  })

  it('surfaces a failure status when the job reports failed', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { job_id: 'j2', status: 'pending' } },
      { body: { status: 'failed', error: 'ffmpeg boom' } },
    ])
    var container = render(
      React.createElement(VideoConfig, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        pollIntervalMs: 0,
      }),
    ).container
    fireEvent.change(container.querySelector('[data-testid="video-cover"]'), {
      target: { files: [FAKE_FILE] },
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="video-generate"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="video-generate"]'))
    await waitFor(function () {
      var status = container.querySelector('[data-testid="video-status"]')
      expect(status).not.toBeNull()
      expect(status.textContent).toContain('ffmpeg boom')
    })
  })

  it('defaults to the cd template', function () {
    var fetchDouble = makeFetchDouble([])
    var container = render(
      React.createElement(VideoConfig, { sessionId: 's1', fetchImpl: fetchDouble }),
    ).container
    expect(container.querySelector('[data-testid="video-template"]').value).toBe('cd')
  })

  it('switching to spectrum sends template in the FormData', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { job_id: 'j1', status: 'pending' } },
      {
        body: {
          status: 'done',
          video_url: '/api/video/s1/download?template=spectrum&size=9:16',
        },
      },
    ])
    var container = render(
      React.createElement(VideoConfig, {
        sessionId: 's1',
        fetchImpl: fetchDouble,
        pollIntervalMs: 0,
      }),
    ).container
    fireEvent.change(container.querySelector('[data-testid="video-template"]'), {
      target: { value: 'spectrum' },
    })
    fireEvent.change(container.querySelector('[data-testid="video-cover"]'), {
      target: { files: [FAKE_FILE] },
    })
    await waitFor(function () {
      expect(container.querySelector('[data-testid="video-generate"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="video-generate"]'))
    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(1)
    })
    var body = fetchDouble.calls[0].opts.body
    expect(body instanceof FormData).toBe(true)
    expect(body.get('template')).toBe('spectrum')
    expect(body.get('size')).toBe('9:16')
  })
})
