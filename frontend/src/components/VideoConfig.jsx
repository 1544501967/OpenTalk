import React, { useState } from 'react'

/**
 * VideoConfig — render the session's audio into a CD-turntable mp4 (抖音).
 *
 * Pick a size (9:16 / 1:1 / 16:9), upload a cover image, click generate →
 * POST /api/video/{id} (multipart) kicks off a background ffmpeg render;
 * poll GET /api/video/jobs/{job_id} until done, then play/download the mp4.
 *
 * Mounted only after the session ends (needs synthesized audio). The parent
 * passes the sessionId (= sessionEnded.session_id).
 *
 * Style: React.createElement + `var` (no JSX/const/let), node v16 / vite 4.
 *
 * @param {Object} props
 * @param {string} props.sessionId
 * @param {function} [props.fetchImpl]  fetch injection for tests.
 * @param {number} [props.pollIntervalMs=1500]
 */
var VIDEO_SIZES = [
  { value: '9:16', label: '9:16 竖屏（抖音）' },
  { value: '1:1', label: '1:1 方形' },
  { value: '16:9', label: '16:9 横屏' },
]

var VIDEO_TEMPLATES = [
  { value: 'cd', label: 'CD 转盘（封面旋转）' },
  { value: 'spectrum', label: '音谱可视化（背景图 + 频谱条）' },
]

export default function VideoConfig(props) {
  var sessionId = props && props.sessionId
  var fetchImpl = (props && props.fetchImpl) || fetch
  var pollIntervalMs = (props && props.pollIntervalMs) || 1500

  var _stTpl = useState('cd')
  var template = _stTpl[0]
  var setTemplate = _stTpl[1]

  var _stSize = useState('9:16')
  var size = _stSize[0]
  var setSize = _stSize[1]

  var _stCover = useState(null)
  var cover = _stCover[0]
  var setCover = _stCover[1]

  var _stVstate = useState('idle') // idle | rendering | done | failed
  var vstate = _stVstate[0]
  var setVstate = _stVstate[1]

  var _stErr = useState(null)
  var verr = _stErr[0]
  var setVerr = _stErr[1]

  var _stUrl = useState(null)
  var videoUrl = _stUrl[0]
  var setVideoUrl = _stUrl[1]

  var pollJob = function (jobId) {
    var tick = function () {
      fetchImpl('/api/video/jobs/' + encodeURIComponent(jobId))
        .then(function (res) {
          if (!res.ok) throw new Error('poll failed: ' + res.status)
          return res.json()
        })
        .then(function (data) {
          if (data.status === 'done') {
            setVstate('done')
            setVideoUrl(data.video_url)
          } else if (data.status === 'failed') {
            setVstate('failed')
            setVerr(data.error || '渲染失败')
          } else {
            setTimeout(tick, pollIntervalMs)
          }
        })
        .catch(function (err) {
          setVstate('failed')
          setVerr(err.message || String(err))
        })
    }
    tick()
  }

  var handleGenerate = function () {
    if (!sessionId || !cover || vstate === 'rendering') return
    setVstate('rendering')
    setVerr(null)
    setVideoUrl(null)
    var form = new FormData()
    form.append('cover', cover)
    form.append('size', size)
    form.append('template', template)
    fetchImpl('/api/video/' + encodeURIComponent(sessionId), { method: 'POST', body: form })
      .then(function (res) {
        if (!res.ok) throw new Error('POST /api/video failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        pollJob(data.job_id)
      })
      .catch(function (err) {
        setVstate('failed')
        setVerr(err.message || String(err))
      })
  }

  var onCoverChange = function (e) {
    var f = e.target.files && e.target.files[0]
    setCover(f || null)
  }

  var busy = vstate === 'rendering'
  var canGenerate = !!sessionId && !!cover && !busy
  var muted = { color: '#666', fontStyle: 'italic', fontSize: 13 }

  var statusEl = null
  if (vstate === 'rendering') {
    statusEl = React.createElement(
      'span',
      { style: muted, 'data-testid': 'video-status' },
      '渲染中…（ffmpeg 较慢，请稍等）',
    )
  } else if (vstate === 'failed') {
    statusEl = React.createElement(
      'span',
      { style: { color: '#cf222e', fontSize: 13 }, 'data-testid': 'video-status' },
      '渲染失败：' + (verr || ''),
    )
  }

  var playerEl = null
  if (vstate === 'done' && videoUrl) {
    playerEl = React.createElement(
      'div',
      { style: { marginTop: '0.5rem', display: 'flex', gap: '0.75rem', alignItems: 'center', flexWrap: 'wrap' } },
      React.createElement('video', {
        controls: true,
        src: videoUrl,
        style: { maxWidth: 220, border: '1px solid #d0d7de', borderRadius: 4 },
        'data-testid': 'video-player',
      }),
      React.createElement(
        'a',
        { href: videoUrl, download: true, 'data-testid': 'video-download' },
        '下载 mp4',
      ),
    )
  }

  return React.createElement(
    'details',
    { 'data-testid': 'video-config', style: { marginBottom: '1rem' } },
    React.createElement(
      'summary',
      { style: { cursor: 'pointer', fontSize: 14, fontWeight: 600 } },
      '生成播客视频（CD 转盘 / 音谱可视化）',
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
      React.createElement('label', { style: { display: 'block', fontSize: 12, color: '#666', margin: '0 0 2px' } }, '模板'),
      React.createElement(
        'select',
        {
          value: template,
          onChange: function (e) {
            setTemplate(e.target.value)
          },
          'data-testid': 'video-template',
          style: { padding: '6px 8px', fontSize: 13, marginBottom: '0.5rem' },
        },
        VIDEO_TEMPLATES.map(function (t) {
          return React.createElement('option', { key: t.value, value: t.value }, t.label)
        }),
      ),
      React.createElement('label', { style: { display: 'block', fontSize: 12, color: '#666', margin: '0 0 2px' } }, '尺寸'),
      React.createElement(
        'select',
        {
          value: size,
          onChange: function (e) {
            setSize(e.target.value)
          },
          'data-testid': 'video-size',
          style: { padding: '6px 8px', fontSize: 13, marginBottom: '0.5rem' },
        },
        VIDEO_SIZES.map(function (s) {
          return React.createElement('option', { key: s.value, value: s.value }, s.label)
        }),
      ),
      React.createElement('label', { style: { display: 'block', fontSize: 12, color: '#666', margin: '0 0 2px' } }, template === 'spectrum' ? '背景图' : 'CD 封面图片'),
      React.createElement('input', {
        type: 'file',
        accept: 'image/*',
        onChange: onCoverChange,
        'data-testid': 'video-cover',
        style: { fontSize: 13, marginBottom: '0.5rem' },
      }),
      React.createElement(
        'div',
        { style: { display: 'flex', gap: '0.5rem', alignItems: 'center' } },
        React.createElement(
          'button',
          {
            type: 'button',
            onClick: handleGenerate,
            disabled: !canGenerate,
            'data-testid': 'video-generate',
            style: {
              padding: '6px 14px',
              fontSize: 13,
              background: canGenerate ? '#1f6feb' : '#aaa',
              color: '#fff',
              border: 'none',
              borderRadius: 4,
              cursor: canGenerate ? 'pointer' : 'not-allowed',
            },
          },
          busy ? '生成中…' : '生成视频',
        ),
        statusEl,
      ),
      playerEl,
    ),
  )
}
