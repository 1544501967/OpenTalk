import React, { useEffect, useState } from 'react'

/**
 * TtsProviderConfig — front-end panel for the TTS supplier (MiMo protocol).
 *
 * Mirrors ProviderConfig's shape: on mount GET /api/tts-provider to init the
 * form, the Save button POSTs to /api/tts-provider which atomically rewrites
 * the TTS keys in .env and clears the MiMo client cache. Fields: base_url /
 * api_key / model / two voices (dropdowns fed by the backend's
 * available_voices — the 9 MiMo voices, single source of truth).
 *
 * The api key is never returned by the server, so we only show a "已设置 /
 * 留空则不改" placeholder, same contract as the LLM provider panel.
 *
 * Style: React.createElement + `var` (no JSX/const/let), node v16 / vite 4.
 *
 * @param {Object} props
 * @param {function(string, Object=): Promise<any>} [props.fetchImpl]
 *   Optional fetch injection for tests. Defaults to global fetch.
 */
export default function TtsProviderConfig(props) {
  var fetchImpl = (props && props.fetchImpl) || fetch

  var _stBase = useState('')
  var baseUrl = _stBase[0]
  var setBaseUrl = _stBase[1]

  var _stKey = useState('')
  var apiKey = _stKey[0]
  var setApiKey = _stKey[1]

  var _stModel = useState('mimo-v2.5-tts')
  var model = _stModel[0]
  var setModel = _stModel[1]

  var _stV1 = useState('白桦')
  var voicePrimary = _stV1[0]
  var setVoicePrimary = _stV1[1]

  var _stV2 = useState('茉莉')
  var voiceSecondary = _stV2[0]
  var setVoiceSecondary = _stV2[1]

  var _stVoices = useState([])
  var availableVoices = _stVoices[0]
  var setAvailableVoices = _stVoices[1]

  var _stKeySet = useState(false)
  var keySet = _stKeySet[0]
  var setKeySet = _stKeySet[1]

  var _stLoaded = useState(false)
  var loaded = _stLoaded[0]
  var setLoaded = _stLoaded[1]

  var _stStatus = useState(null)
  var status = _stStatus[0]
  var setStatus = _stStatus[1]

  var _stSaving = useState(false)
  var saving = _stSaving[0]
  var setSaving = _stSaving[1]

  useEffect(function () {
    var cancelled = false
    fetchImpl('/api/tts-provider')
      .then(function (res) {
        if (!res.ok) throw new Error('GET /api/tts-provider failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        if (cancelled) return
        setBaseUrl(data.base_url || '')
        setModel(data.model || 'mimo-v2.5-tts')
        setVoicePrimary(data.voice_primary || '白桦')
        setVoiceSecondary(data.voice_secondary || '茉莉')
        setAvailableVoices(Array.isArray(data.available_voices) ? data.available_voices : [])
        setKeySet(!!data.key_set)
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

  var handleSave = function () {
    if (saving) return
    setSaving(true)
    setStatus(null)
    var body = {
      api_key: apiKey,
      base_url: baseUrl,
      model: model,
      voice_primary: voicePrimary,
      voice_secondary: voiceSecondary,
    }
    fetchImpl('/api/tts-provider', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
      .then(function (res) {
        if (!res.ok) throw new Error('POST /api/tts-provider failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        setKeySet(!!data.key_set)
        setApiKey('')
        setStatus({ ok: true, message: 'TTS 供应商配置已保存。' })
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

  var voiceOptions = availableVoices.length > 0 ? availableVoices : [voicePrimary, voiceSecondary]

  return React.createElement(
    'details',
    { 'data-testid': 'tts-provider-config', style: { marginBottom: '1rem' } },
    React.createElement(
      'summary',
      { style: { cursor: 'pointer', fontSize: 14, fontWeight: 600 } },
      'TTS 语音供应商配置',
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
      React.createElement('label', { style: labelStyle, htmlFor: 'tts-base-url' }, 'Base URL'),
      React.createElement('input', {
        id: 'tts-base-url',
        type: 'text',
        value: baseUrl,
        onChange: function (e) {
          setBaseUrl(e.target.value)
        },
        placeholder: 'https://api.xiaomimimo.com/v1',
        'data-testid': 'tts-provider-base-url',
        style: inputStyle,
        disabled: !loaded,
      }),

      React.createElement('label', { style: labelStyle, htmlFor: 'tts-api-key' }, 'API Key'),
      React.createElement('input', {
        id: 'tts-api-key',
        type: 'password',
        value: apiKey,
        onChange: function (e) {
          setApiKey(e.target.value)
        },
        placeholder: keySet ? '（已设置，留空则不改）' : '填入 MiMo API Key',
        'data-testid': 'tts-provider-api-key',
        style: inputStyle,
        autoComplete: 'off',
      }),

      React.createElement('label', { style: labelStyle, htmlFor: 'tts-model' }, 'TTS 模型'),
      React.createElement('input', {
        id: 'tts-model',
        type: 'text',
        value: model,
        onChange: function (e) {
          setModel(e.target.value)
        },
        placeholder: 'mimo-v2.5-tts',
        'data-testid': 'tts-provider-model',
        style: inputStyle,
      }),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'tts-voice-primary' },
        '发言人 A 音色',
      ),
      React.createElement(
        'select',
        {
          id: 'tts-voice-primary',
          value: voicePrimary,
          onChange: function (e) {
            setVoicePrimary(e.target.value)
          },
          'data-testid': 'tts-provider-voice-primary',
          style: inputStyle,
          disabled: !loaded,
        },
        voiceOptions.map(function (v) {
          return React.createElement('option', { key: v, value: v }, v)
        }),
      ),

      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'tts-voice-secondary' },
        '发言人 B 音色',
      ),
      React.createElement(
        'select',
        {
          id: 'tts-voice-secondary',
          value: voiceSecondary,
          onChange: function (e) {
            setVoiceSecondary(e.target.value)
          },
          'data-testid': 'tts-provider-voice-secondary',
          style: inputStyle,
          disabled: !loaded,
        },
        voiceOptions.map(function (v) {
          return React.createElement('option', { key: v, value: v }, v)
        }),
      ),

      React.createElement(
        'div',
        { style: { marginTop: '0.5rem', display: 'flex', gap: '0.5rem', alignItems: 'center' } },
        React.createElement(
          'button',
          {
            type: 'button',
            onClick: handleSave,
            disabled: !loaded || saving,
            'data-testid': 'tts-provider-save',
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
          saving ? '保存中…' : '保存 TTS 配置',
        ),
        status
          ? React.createElement(
              'span',
              {
                style: { color: status.ok ? '#1a7f37' : '#cf222e', fontSize: 13 },
                'data-testid': 'tts-provider-status',
                'data-ok': status.ok ? 'true' : 'false',
              },
              status.message,
            )
          : null,
      ),
    ),
  )
}
