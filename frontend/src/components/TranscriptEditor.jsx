import React, { useState, useEffect } from 'react'
import { transcriptToEditText, parseEditedText } from './transcriptEditorUtils'

/**
 * TranscriptEditor — edit a finished session's transcript text and overwrite it.
 *
 * Why: LLM streaming segmentation occasionally cuts a sentence mid-thought
 * ("超级" / "模式识别机" as two segments). This lets the user fix it by hand:
 * the transcript is shown as a textarea of `[speaker] text` lines (one per
 * segment), the user merges/splits/edits, and Save PUTs the parsed edit to
 * /api/sessions/{sessionId}/transcript. Editing is decoupled from TTS — after
 * saving the user clicks the existing 「合成语音」 button to re-synthesize.
 *
 * Loading: when no `initialTranscript` is passed (main-panel use), GET
 * /api/sessions/{sessionId} with a short retry loop. The retry covers the race
 * where `session_ended` is emitted before the transcript is flushed to disk
 * (the GET returns 404/null until the row + file land). HistoryPanel passes
 * `initialTranscript` (it already fetched the detail) so no request is made.
 *
 * Style: React.createElement + `var` (no JSX/const/let), node v16 / vite 4.
 *
 * @param {Object} props
 * @param {string} props.sessionId              Session to edit.
 * @param {Object} [props.initialTranscript]    Pre-fetched transcript (HistoryPanel).
 * @param {function} [props.fetchImpl]          fetch injection (tests).
 * @param {function} [props.onSaved]            Callback after a successful save.
 * @param {number} [props.retryDelayMs=400]     Delay between load retries (tests).
 */
var MAX_RETRIES = 3

export default function TranscriptEditor(props) {
  var sessionId = props && props.sessionId
  var initialTranscript = props && props.initialTranscript
  var fetchImpl = (props && props.fetchImpl) || fetch
  var onSaved = props && props.onSaved
  var retryDelayMs = props && typeof props.retryDelayMs === 'number' ? props.retryDelayMs : 400

  var _stText = useState('')
  var text = _stText[0]
  var setText = _stText[1]

  var _stLoading = useState(!initialTranscript)
  var loading = _stLoading[0]
  var setLoading = _stLoading[1]

  var _stSaving = useState(false)
  var saving = _stSaving[0]
  var setSaving = _stSaving[1]

  var _stStatus = useState(null)
  var status = _stStatus[0]
  var setStatus = _stStatus[1]

  var _stFailed = useState(false)
  var loadFailed = _stFailed[0]
  var setLoadFailed = _stFailed[1]

  useEffect(
    function () {
      if (!sessionId) return undefined
      if (initialTranscript) {
        setText(transcriptToEditText(initialTranscript))
        setLoading(false)
        return undefined
      }
      var cancelled = false
      var timer = null
      var attempt = 0

      var finish = function (ok, value) {
        if (cancelled) return
        if (ok) {
          setText(value)
          setLoading(false)
        } else {
          setLoadFailed(true)
          setLoading(false)
        }
      }

      var tryFetch = function () {
        attempt += 1
        fetchImpl('/api/sessions/' + encodeURIComponent(sessionId))
          .then(function (res) {
            if (!res.ok) return null
            return res.json()
          })
          .then(function (data) {
            if (cancelled) return
            if (data && data.transcript) {
              finish(true, transcriptToEditText(data.transcript))
            } else if (attempt < MAX_RETRIES) {
              timer = setTimeout(tryFetch, retryDelayMs)
            } else {
              finish(false)
            }
          })
          .catch(function () {
            if (cancelled) return
            if (attempt < MAX_RETRIES) {
              timer = setTimeout(tryFetch, retryDelayMs)
            } else {
              finish(false)
            }
          })
      }

      tryFetch()
      return function () {
        cancelled = true
        if (timer) clearTimeout(timer)
      }
    },
    [sessionId],
  )

  var handleSave = function () {
    if (saving || loading || loadFailed) return
    var payload = parseEditedText(text)
    if (payload.messages.length === 0) {
      setStatus({ ok: false, message: '没有可保存的内容' })
      return
    }
    setSaving(true)
    setStatus(null)
    fetchImpl('/api/sessions/' + encodeURIComponent(sessionId) + '/transcript', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
      .then(function (res) {
        if (!res.ok) throw new Error('PUT failed: ' + res.status)
        return res.json()
      })
      .then(function () {
        setStatus({ ok: true, message: '已保存。如需语音请重新点「合成语音」' })
        if (typeof onSaved === 'function') onSaved()
      })
      .catch(function (err) {
        setStatus({ ok: false, message: '保存失败：' + (err.message || String(err)) })
      })
      .finally(function () {
        setSaving(false)
      })
  }

  var textareaStyle = {
    minHeight: 200,
    width: '100%',
    boxSizing: 'border-box',
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    fontSize: 13,
    padding: '8px 10px',
    resize: 'vertical',
    borderRadius: 4,
    border: '1px solid #d0d7de',
  }
  var labelStyle = { display: 'block', fontSize: 12, color: '#666', margin: '0 0 4px' }
  var saveDisabled = saving || loading || loadFailed

  return React.createElement(
    'div',
    {
      'data-testid': 'transcript-editor',
      style: { marginTop: '0.75rem', padding: '0.6rem', background: '#f6f8fa', borderRadius: 6 },
    },
    React.createElement(
      'label',
      { style: labelStyle, htmlFor: 'transcript-editor-' + sessionId },
      '编辑 transcript（每行 [speaker] 文字；删换行=合并，加 [speaker]=拆分）',
    ),
    React.createElement('textarea', {
      id: 'transcript-editor-' + sessionId,
      value: text,
      onChange: function (e) {
        setText(e.target.value)
      },
      disabled: loading || saving,
      'data-testid': 'transcript-editor-textarea',
      style: textareaStyle,
      spellCheck: false,
    }),
    React.createElement(
      'div',
      { style: { marginTop: '0.4rem', display: 'flex', gap: '0.5rem', alignItems: 'center' } },
      React.createElement(
        'button',
        {
          type: 'button',
          onClick: handleSave,
          disabled: saveDisabled,
          'data-testid': 'transcript-editor-save',
          style: {
            padding: '6px 14px',
            fontSize: 13,
            background: saveDisabled ? '#aaa' : '#1f6feb',
            color: '#fff',
            border: 'none',
            borderRadius: 4,
            cursor: saveDisabled ? 'not-allowed' : 'pointer',
          },
        },
        saving ? '保存中…' : '保存编辑',
      ),
      loading
        ? React.createElement(
            'span',
            { style: { color: '#666', fontSize: 13 }, 'data-testid': 'transcript-editor-loading' },
            '加载对话文本…',
          )
        : null,
      loadFailed
        ? React.createElement(
            'span',
            { style: { color: '#cf222e', fontSize: 13 }, 'data-testid': 'transcript-editor-load-failed' },
            '对话文本尚未就绪，请稍后重试',
          )
        : null,
      status
        ? React.createElement(
            'span',
            {
              style: { color: status.ok ? '#1a7f37' : '#cf222e', fontSize: 13 },
              'data-testid': 'transcript-editor-status',
              'data-ok': status.ok ? 'true' : 'false',
            },
            status.message,
          )
        : null,
    ),
  )
}
