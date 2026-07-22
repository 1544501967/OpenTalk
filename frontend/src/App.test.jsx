import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, waitFor } from '@testing-library/react'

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
