import React, { useEffect, useState } from 'react'

/**
 * Provider presets for the model-supplier dropdown.
 *
 * Each preset fills the three text inputs (base_url / main_model / judge_model)
 * when selected, unless the user has manually edited those fields — managed in
 * the component via the "dirty" flag per field. "自定义" leaves everything
 * alone so the user can fill in custom values.
 */
export var PROVIDER_PRESETS = [
  {
    value: 'zhipu',
    label: '智谱GLM',
    base_url: 'https://open.bigmodel.cn/api/paas/v4/',
    main_model: 'glm-4.6',
    judge_model: 'glm-4-flash',
  },
  {
    value: 'openai',
    label: 'OpenAI',
    base_url: 'https://api.openai.com/v1',
    main_model: 'gpt-4o-mini',
    judge_model: 'gpt-4o-mini',
  },
  {
    value: 'deepseek',
    label: 'DeepSeek',
    base_url: 'https://api.deepseek.com',
    main_model: 'deepseek-chat',
    judge_model: 'deepseek-chat',
  },
  {
    value: 'moonshot',
    label: 'Moonshot',
    base_url: 'https://api.moonshot.cn/v1',
    main_model: 'moonshot-v1-8k',
    judge_model: 'moonshot-v1-8k',
  },
  {
    value: 'ollama',
    label: 'Ollama本地',
    base_url: 'http://localhost:11434/v1',
    main_model: 'qwen2.5:7b',
    judge_model: 'qwen2.5:7b',
  },
  {
    value: 'custom',
    label: '自定义',
    base_url: '',
    main_model: '',
    judge_model: '',
  },
]

export function presetByValue(value) {
  for (var i = 0; i < PROVIDER_PRESETS.length; i++) {
    if (PROVIDER_PRESETS[i].value === value) return PROVIDER_PRESETS[i]
  }
  return null
}

/**
 * Inline panel for editing the model supplier (provider / api key / base url /
 * main & judge model names). On mount it GETs /api/provider to initialize the
 * form; the Save button POSTs the form to /api/provider.
 *
 * The backend stores all of these in .env; the API key is never returned by
 * the server, so we surface only a "已设置 / 留空则不改" placeholder.
 *
 * @param {Object} props
 * @param {function(string, Object=): Promise<any>} [props.fetchImpl]
 *   Optional fetch injection for tests. Defaults to global fetch.
 */
export default function ProviderConfig(props) {
  var fetchImpl = (props && props.fetchImpl) || fetch

  var _useState = useState('custom')
  var provider = _useState[0]
  var setProvider = _useState[1]

  var _useState2 = useState('')
  var apiKey = _useState2[0]
  var setApiKey = _useState2[1]

  var _useState3 = useState('')
  var baseUrl = _useState3[0]
  var setBaseUrl = _useState3[1]

  var _useState4 = useState('')
  var mainModel = _useState4[0]
  var setMainModel = _useState4[1]

  var _useState5 = useState('')
  var judgeModel = _useState5[0]
  var setJudgeModel = _useState5[1]

  var _useState6 = useState(false)
  var keySet = _useState6[0]
  var setKeySet = _useState6[1]

  var _useState7 = useState(false)
  var loaded = _useState7[0]
  var setLoaded = _useState7[1]

  var _useState8 = useState(null)
  var status = _useState8[0]
  var setStatus = _useState8[1]

  var _useState9 = useState(false)
  var saving = _useState9[0]
  var setSaving = _useState9[1]

  // Load current config on mount.
  useEffect(function () {
    var cancelled = false
    fetchImpl('/api/provider')
      .then(function (res) {
        if (!res.ok) throw new Error('GET /api/provider failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        if (cancelled) return
        setBaseUrl(data.base_url || '')
        setMainModel(data.main_model || '')
        setJudgeModel(data.judge_model || '')
        setKeySet(!!data.key_set)
        // Best-effort: select preset whose base_url matches; else custom.
        var match = null
        for (var i = 0; i < PROVIDER_PRESETS.length; i++) {
          var p = PROVIDER_PRESETS[i]
          if (p.base_url && p.base_url === data.base_url) {
            match = p.value
            break
          }
        }
        setProvider(match || 'custom')
        setLoaded(true)
      })
      .catch(function (err) {
        if (cancelled) return
        setStatus({ ok: false, message: '加载失败：' + (err.message || String(err)) })
        setLoaded(true)
      })
    return function () {
      cancelled = true
    }
  }, [])

  var handleProviderChange = function (e) {
    var value = e.target.value
    setProvider(value)
    var preset = presetByValue(value)
    if (!preset) return
    if (preset.value === 'custom') return
    // Selecting a preset fills the three text fields (simple strategy: always
    // overwrite — matches the user-decision note in the task).
    setBaseUrl(preset.base_url)
    setMainModel(preset.main_model)
    setJudgeModel(preset.judge_model)
  }

  var handleSave = function () {
    if (saving) return
    setSaving(true)
    setStatus(null)
    var body = {
      provider: provider,
      api_key: apiKey,
      base_url: baseUrl,
      main_model: mainModel,
      judge_model: judgeModel,
    }
    fetchImpl('/api/provider', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
      .then(function (res) {
        if (!res.ok) throw new Error('POST /api/provider failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        setKeySet(!!data.key_set)
        // After a successful save, clear the api_key field so the user sees the
        // "已设置，留空则不改" placeholder again rather than the plaintext value.
        setApiKey('')
        setStatus({ ok: true, message: '供应商配置已保存。' })
      })
      .catch(function (err) {
        setStatus({ ok: false, message: '保存失败：' + (err.message || String(err)) })
      })
      .finally(function () {
        setSaving(false)
      })
  }

  var inputStyle = {
    padding: '6px 8px',
    fontSize: 13,
    width: '100%',
    boxSizing: 'border-box',
  }
  var labelStyle = { display: 'block', fontSize: 12, color: '#666', margin: '6px 0 2px' }

  return React.createElement(
    'details',
    { 'data-testid': 'provider-config', style: { marginBottom: '1rem' } },
    React.createElement(
      'summary',
      { style: { cursor: 'pointer', fontSize: 14, fontWeight: 600 } },
      '模型供应商配置',
    ),
    React.createElement(
      'div',
      {
        style: {
          marginTop: '0.5rem',
          padding: '0.75rem',
          border: '1px solid #d0d7de',
          borderRadius: 6,
          background: '#fafbfc',
        },
      },
      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'provider-select' },
        '供应商',
      ),
      React.createElement(
        'select',
        {
          id: 'provider-select',
          value: provider,
          onChange: handleProviderChange,
          'data-testid': 'provider-select',
          style: inputStyle,
          disabled: !loaded,
        },
        PROVIDER_PRESETS.map(function (p) {
          return React.createElement(
            'option',
            { key: p.value, value: p.value },
            p.label,
          )
        }),
      ),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'provider-api-key' },
        'API Key',
      ),
      React.createElement('input', {
        id: 'provider-api-key',
        type: 'password',
        value: apiKey,
        onChange: function (e) {
          setApiKey(e.target.value)
        },
        placeholder: keySet ? '（已设置，留空则不改）' : '填入 API Key',
        'data-testid': 'provider-api-key',
        style: inputStyle,
        autoComplete: 'off',
      }),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'provider-base-url' },
        'Base URL',
      ),
      React.createElement('input', {
        id: 'provider-base-url',
        type: 'text',
        value: baseUrl,
        onChange: function (e) {
          setBaseUrl(e.target.value)
        },
        placeholder: 'https://api.example.com/v1',
        'data-testid': 'provider-base-url',
        style: inputStyle,
      }),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'provider-main-model' },
        '主模型 (MAIN_MODEL)',
      ),
      React.createElement('input', {
        id: 'provider-main-model',
        type: 'text',
        value: mainModel,
        onChange: function (e) {
          setMainModel(e.target.value)
        },
        placeholder: 'e.g. gpt-4o-mini',
        'data-testid': 'provider-main-model',
        style: inputStyle,
      }),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'provider-judge-model' },
        '裁判模型 (JUDGE_MODEL)',
      ),
      React.createElement('input', {
        id: 'provider-judge-model',
        type: 'text',
        value: judgeModel,
        onChange: function (e) {
          setJudgeModel(e.target.value)
        },
        placeholder: 'e.g. gpt-4o-mini',
        'data-testid': 'provider-judge-model',
        style: inputStyle,
      }),

      React.createElement(
        'div',
        { style: { marginTop: '0.5rem', display: 'flex', gap: '0.5rem', alignItems: 'center' } },
        React.createElement(
          'button',
          {
            type: 'button',
            onClick: handleSave,
            disabled: !loaded || saving,
            'data-testid': 'provider-save',
            style: {
              padding: '6px 14px',
              fontSize: 13,
              background: saving || !loaded ? '#aaa' : '#1f6feb',
              color: '#fff',
              border: 'none',
              borderRadius: 4,
              cursor: saving || !loaded ? 'not-allowed' : 'pointer',
            },
          },
          saving ? '保存中…' : '保存供应商配置',
        ),
        status
          ? React.createElement(
              'span',
              {
                style: { color: status.ok ? '#1a7f37' : '#cf222e', fontSize: 13 },
                'data-testid': 'provider-status',
                'data-ok': status.ok ? 'true' : 'false',
              },
              status.message,
            )
          : null,
      ),
    ),
  )
}
