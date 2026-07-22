import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, fireEvent, waitFor } from '@testing-library/react'

import ProviderConfig, { PROVIDER_PRESETS, presetByValue } from './ProviderConfig.jsx'

// Build a controllable fetch double that returns queued JSON responses in order.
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

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
})

describe('presetByValue', function () {
  it('returns the matching preset object', function () {
    var zhipu = presetByValue('zhipu')
    expect(zhipu).not.toBeNull()
    expect(zhipu.label).toBe('智谱GLM')
    expect(zhipu.base_url).toContain('bigmodel')
  })

  it('returns null for unknown preset', function () {
    expect(presetByValue('does-not-exist')).toBeNull()
  })

  it('exposes the 6 documented presets', function () {
    var values = PROVIDER_PRESETS.map(function (p) {
      return p.value
    })
    expect(values).toEqual(['zhipu', 'openai', 'deepseek', 'moonshot', 'ollama', 'custom'])
  })
})

describe('ProviderConfig mount', function () {
  beforeEach(function () {
    cleanup()
  })

  it('GETs /api/provider on mount and populates the form', async function () {
    var fetchDouble = makeFetchDouble([
      {
        body: {
          base_url: 'https://open.bigmodel.cn/api/paas/v4/',
          main_model: 'glm-4-flash',
          judge_model: 'glm-4-flash',
          key_set: true,
        },
      },
    ])
    var container = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(1)
    })
    expect(fetchDouble.calls[0].url).toBe('/api/provider')

    await waitFor(function () {
      expect(container.querySelector('[data-testid="provider-base-url"]').value).toContain(
        'bigmodel',
      )
    })
    expect(container.querySelector('[data-testid="provider-main-model"]').value).toBe('glm-4-flash')
    expect(container.querySelector('[data-testid="provider-judge-model"]').value).toBe('glm-4-flash')
    // key_set=true => placeholder shows the "已设置" hint.
    expect(
      container.querySelector('[data-testid="provider-api-key"]').placeholder,
    ).toContain('已设置')
  })

  it('uses the "留空则不改" placeholder when key is set, otherwise prompts for key', async function () {
    // First render: key_set true.
    var fetchDoubleSet = makeFetchDouble([
      { body: { base_url: '', main_model: '', judge_model: '', key_set: true } },
    ])
    var container1 = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDoubleSet }),
    ).container
    await waitFor(function () {
      expect(container1.querySelector('[data-testid="provider-api-key"]').placeholder).toContain(
        '已设置',
      )
    })
    cleanup()

    // Second render: key_set false.
    var fetchDoubleUnset = makeFetchDouble([
      { body: { base_url: '', main_model: '', judge_model: '', key_set: false } },
    ])
    var container2 = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDoubleUnset }),
    ).container
    await waitFor(function () {
      expect(container2.querySelector('[data-testid="provider-api-key"]').placeholder).toContain(
        'API Key',
      )
    })
  })
})

describe('ProviderConfig preset selection', function () {
  it('fills base_url / main_model / judge_model when a preset is chosen', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { base_url: '', main_model: '', judge_model: '', key_set: false } },
    ])
    var container = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    // Wait for mount GET to complete (form becomes editable).
    await waitFor(function () {
      expect(container.querySelector('[data-testid="provider-select"]').disabled).toBe(false)
    })

    fireEvent.change(container.querySelector('[data-testid="provider-select"]'), {
      target: { value: 'deepseek' },
    })

    expect(container.querySelector('[data-testid="provider-base-url"]').value).toBe(
      'https://api.deepseek.com',
    )
    expect(container.querySelector('[data-testid="provider-main-model"]').value).toBe(
      'deepseek-chat',
    )
    expect(container.querySelector('[data-testid="provider-judge-model"]').value).toBe(
      'deepseek-chat',
    )
  })

  it('selecting "自定义" does not clobber existing field values', async function () {
    var fetchDouble = makeFetchDouble([
      {
        body: {
          base_url: 'https://my.custom/v1',
          main_model: 'my-m',
          judge_model: 'my-j',
          key_set: false,
        },
      },
    ])
    var container = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDouble }),
    ).container
    await waitFor(function () {
      expect(container.querySelector('[data-testid="provider-base-url"]').value).toBe(
        'https://my.custom/v1',
      )
    })

    fireEvent.change(container.querySelector('[data-testid="provider-select"]'), {
      target: { value: 'custom' },
    })

    // Fields unchanged.
    expect(container.querySelector('[data-testid="provider-base-url"]').value).toBe(
      'https://my.custom/v1',
    )
    expect(container.querySelector('[data-testid="provider-main-model"]').value).toBe('my-m')
    expect(container.querySelector('[data-testid="provider-judge-model"]').value).toBe('my-j')
  })
})

describe('ProviderConfig save', function () {
  it('POSTs the form body to /api/provider on save click', async function () {
    var fetchDouble = makeFetchDouble([
      // mount GET
      {
        body: {
          base_url: 'https://open.bigmodel.cn/api/paas/v4/',
          main_model: 'glm-4-flash',
          judge_model: 'glm-4-flash',
          key_set: true,
        },
      },
      // POST response
      {
        body: {
          ok: true,
          provider: 'zhipu',
          base_url: 'https://open.bigmodel.cn/api/paas/v4/',
          main_model: 'glm-4.6',
          judge_model: 'glm-4-flash',
          key_set: true,
        },
      },
    ])

    var container = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="provider-save"]').disabled).toBe(false)
    })

    // Edit a field then click save.
    fireEvent.change(container.querySelector('[data-testid="provider-main-model"]'), {
      target: { value: 'glm-4.6' },
    })
    fireEvent.click(container.querySelector('[data-testid="provider-save"]'))

    await waitFor(function () {
      expect(fetchDouble.calls.length).toBe(2)
    })
    var postCall = fetchDouble.calls[1]
    expect(postCall.url).toBe('/api/provider')
    expect(postCall.opts.method).toBe('POST')
    expect(postCall.opts.headers['Content-Type']).toBe('application/json')
    var sent = JSON.parse(postCall.opts.body)
    expect(sent.provider).toBe('zhipu')
    expect(sent.main_model).toBe('glm-4.6')
    expect(sent.judge_model).toBe('glm-4-flash')
    expect(sent.base_url).toContain('bigmodel')

    // Status message rendered with ok=true.
    await waitFor(function () {
      var status = container.querySelector('[data-testid="provider-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('true')
      expect(status.textContent).toContain('已保存')
    })
  })

  it('renders a failure status when POST returns non-ok', async function () {
    var fetchDouble = makeFetchDouble([
      { body: { base_url: '', main_model: '', judge_model: '', key_set: false } },
      { ok: false, status: 500, body: { detail: 'boom' } },
    ])
    var container = render(
      React.createElement(ProviderConfig, { fetchImpl: fetchDouble }),
    ).container

    await waitFor(function () {
      expect(container.querySelector('[data-testid="provider-save"]').disabled).toBe(false)
    })
    fireEvent.click(container.querySelector('[data-testid="provider-save"]'))

    await waitFor(function () {
      var status = container.querySelector('[data-testid="provider-status"]')
      expect(status).not.toBeNull()
      expect(status.getAttribute('data-ok')).toBe('false')
      expect(status.textContent).toContain('保存失败')
    })
  })
})
