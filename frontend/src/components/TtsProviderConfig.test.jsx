import { describe, it, expect, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor, fireEvent } from '@testing-library/react'

import TtsProviderConfig from './TtsProviderConfig.jsx'

// Queue-based fetch double (same shape as ProviderConfig.test.jsx).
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

var NINE_VOICES = [
  '白桦',
  '茉莉',
  '苏打',
  '冰糖',
  'Mia',
  'Chloe',
  'Milo',
  'Dean',
  'mimo_default',
]

var GET_BODY = {
  base_url: 'https://api.xiaomimimo.com/v1',
  model: 'mimo-v2.5-tts',
  voice_primary: '白桦',
  voice_secondary: '茉莉',
  available_voices: NINE_VOICES,
  key_set: true,
}

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
})

describe('TtsProviderConfig mount', function () {
  it('GETs /api/tts-provider and populates fields + voice dropdowns', async function () {
    var fetchDouble = makeFetchDouble([{ body: GET_BODY }])
    var container = render(
      React.createElement(TtsProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(1)
    })
    expect(fetchDouble.calls[0].url).toBe('/api/tts-provider')

    await waitFor(function () {
      expect(container.querySelector('[data-testid="tts-provider-base-url"]').value).toContain(
        'xiaomimimo',
      )
    })
    expect(container.querySelector('[data-testid="tts-provider-model"]').value).toBe('mimo-v2.5-tts')
    expect(container.querySelector('[data-testid="tts-provider-voice-primary"]').value).toBe('白桦')
    expect(container.querySelector('[data-testid="tts-provider-voice-secondary"]').value).toBe(
      '茉莉',
    )
    // Voice dropdown seeded from available_voices (9 options).
    var opts = container.querySelectorAll(
      '[data-testid="tts-provider-voice-primary"] option',
    )
    expect(opts.length).toBe(9)
    // key_set=true → placeholder shows the "已设置" hint; key value not echoed.
    expect(
      container.querySelector('[data-testid="tts-provider-api-key"]').placeholder,
    ).toContain('已设置')
  })

  it('uses the "留空则不改" placeholder only when key_set is false', async function () {
    var fetchDouble = makeFetchDouble([
      { body: Object.assign({}, GET_BODY, { key_set: false }) },
    ])
    var container = render(
      React.createElement(TtsProviderConfig, { fetchImpl: fetchDouble }),
    ).container
    await waitFor(function () {
      expect(
        container.querySelector('[data-testid="tts-provider-api-key"]').placeholder,
      ).toContain('API Key')
    })
  })
})

describe('TtsProviderConfig save', function () {
  it('POSTs the form to /api/tts-provider on save click', async function () {
    var fetchDouble = makeFetchDouble([
      { body: GET_BODY },
      { body: { ok: true, key_set: true } },
    ])
    var container = render(
      React.createElement(TtsProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="tts-provider-save"]').disabled).toBe(false)
    })

    // Change a voice, then save.
    fireEvent.change(container.querySelector('[data-testid="tts-provider-voice-primary"]'), {
      target: { value: '苏打' },
    })
    fireEvent.click(container.querySelector('[data-testid="tts-provider-save"]'))

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(2)
    })
    var postCall = fetchDouble.calls[1]
    expect(postCall.url).toBe('/api/tts-provider')
    expect(postCall.opts.method).toBe('POST')
    expect(postCall.opts.headers['Content-Type']).toBe('application/json')
    var sent = JSON.parse(postCall.opts.body)
    expect(sent.voice_primary).toBe('苏打')
    expect(sent.voice_secondary).toBe('茉莉')
    expect(sent.model).toBe('mimo-v2.5-tts')
    expect(sent.base_url).toContain('xiaomimimo')

    await waitFor(function () {
      var status = container.querySelector('[data-testid="tts-provider-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('true')
      expect(status.textContent).toContain('已保存')
    })
  })

  it('renders a failure status when POST returns non-ok', async function () {
    var fetchDouble = makeFetchDouble([
      { body: GET_BODY },
      { ok: false, status: 500, body: {} },
    ])
    var container = render(
      React.createElement(TtsProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="tts-provider-save"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="tts-provider-save"]'))

    await waitFor(function () {
      var status = container.querySelector('[data-testid="tts-provider-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('false')
      expect(status.textContent).toContain('保存失败')
    })
  })
})
