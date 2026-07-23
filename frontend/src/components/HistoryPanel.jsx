import React, { useState, useEffect } from 'react'
import DialogueStream from './DialogueStream.jsx'
import TranscriptEditor from './TranscriptEditor.jsx'

/**
 * HistoryPanel — browse past OpenTalk sessions (plan §12 R3 history UI).
 *
 * REST contract (implemented by the backend history module):
 *   GET    /api/sessions?q=&template=&limit=50&offset=0
 *          → { sessions: [...], total }
 *   GET    /api/sessions/{id}
 *          → { ..., transcript: { messages, interruptions, agents }, audio_url }
 *   GET    /api/sessions/{id}/audio  → wav (reached via detail.audio_url)
 *   DELETE /api/sessions/{id}        → { ok: true }
 *
 * The list renders one row per session (topic / template / time / duration /
 * interruptions / audio marker). Clicking a row expands an inline detail that
 * plays back the saved transcript through the shared DialogueStream and, when
 * the session has audio, exposes an <audio controls> player plus a download
 * link.
 *
 * Style note: this file follows the repo convention of React.createElement +
 * `var` (no JSX / const / let) for node v16 / vite 4 compatibility.
 */

// Self-contained template filter options. The empty value means "全部" (no
// filter). HistoryPanel does not depend on /api/templates so it works in
// isolation; callers may override via the `templateOptions` prop.
var DEFAULT_TEMPLATE_OPTIONS = [
  { value: '', label: '全部模板' },
  { value: 'host_guest', label: 'Host / Guest' },
  { value: 'debate', label: '正反方辩论' },
  { value: 'teacher_student', label: '师生问答' },
  { value: 'casual_chat', label: '平辈闲聊' },
]

var PAGE_LIMIT = 50

var mutedStyle = {
  color: '#888',
  fontStyle: 'italic',
  padding: '0.75rem 0',
}

/**
 * Convert a saved transcript ({ messages, interruptions }) into the event
 * shape DialogueStream consumes ({ type: 'sentence' | 'interruption', ... }).
 *
 * The backend transcript schema is tolerated on purpose: a message may carry
 * either a flat `text`/`content` string or a `segments` array of sentence
 * strings or { text } objects. Interruptions are appended after the messages.
 * This keeps the panel rendering even if the exact field names evolve.
 */
export function transcriptToEvents(transcript) {
  var events = []
  if (!transcript || typeof transcript !== 'object') return events

  var messages = transcript.messages || transcript.events
  if (Array.isArray(messages)) {
    for (var i = 0; i < messages.length; i++) {
      var m = messages[i]
      if (!m) continue
      var speaker = m.speaker || m.agent || m.role || 'agent'
      if (Array.isArray(m.segments) && m.segments.length > 0) {
        for (var j = 0; j < m.segments.length; j++) {
          var seg = m.segments[j]
          var segText = typeof seg === 'string' ? seg : seg && (seg.text || seg.content)
          if (segText) {
            events.push({
              type: 'sentence',
              speaker: speaker,
              segment_order: j,
              text: segText,
            })
          }
        }
      } else {
        // No segments (or empty) → fall back to the flat message text. The
        // real transcript carries both `content` and `segments`; this covers
        // messages that were saved before segmentation or got an empty array.
        var text = m.text || m.content || m.message
        if (text) {
          events.push({ type: 'sentence', speaker: speaker, text: text })
        }
      }
    }
  }

  var interruptions = transcript.interruptions
  if (Array.isArray(interruptions)) {
    for (var k = 0; k < interruptions.length; k++) {
      var it = interruptions[k]
      if (!it) continue
      events.push({
        type: 'interruption',
        by: it.by || it.interrupter || null,
        target: it.target || it.interrupted || null,
        reason: it.reason || '',
      })
    }
  }
  return events
}

/** Format a duration in seconds as "M:SS". Defends against bad input. */
export function formatDuration(seconds) {
  var s = Math.max(0, Math.floor(Number(seconds) || 0))
  var m = Math.floor(s / 60)
  var rem = s % 60
  return m + ':' + (rem < 10 ? '0' + rem : '' + rem)
}

/** Format an ISO timestamp; fall back to the raw value when unparseable. */
export function formatDate(iso) {
  if (!iso) return '—'
  var d = new Date(iso)
  if (isNaN(d.getTime())) return String(iso)
  return d.toLocaleString()
}

/** Immutably set one keyed entry in a state map (id -> value). */
function setMapEntry(setter, id, value) {
  setter(function (prev) {
    var next = Object.assign({}, prev)
    next[id] = value
    return next
  })
}

/**
 * @param {Object} [props]
 * @param {Array<{value:string,label:string}>} [props.templateOptions]
 *   Override the template filter dropdown options.
 */
export default function HistoryPanel(props) {
  var templateOptions =
    props && Array.isArray(props.templateOptions) ? props.templateOptions : DEFAULT_TEMPLATE_OPTIONS

  var _stSearch = useState('')
  var searchText = _stSearch[0]
  var setSearchText = _stSearch[1]

  // Applied query — only updated on explicit submit so typing does not spam
  // the API. The list-fetch effect depends on this value.
  var _stQuery = useState('')
  var query = _stQuery[0]
  var setQuery = _stQuery[1]

  var _stFilter = useState('')
  var templateFilter = _stFilter[0]
  var setTemplateFilter = _stFilter[1]

  var _stSessions = useState([])
  var sessions = _stSessions[0]
  var setSessions = _stSessions[1]

  var _stTotal = useState(0)
  var total = _stTotal[0]
  var setTotal = _stTotal[1]

  var _stLoading = useState(true)
  var loading = _stLoading[0]
  var setLoading = _stLoading[1]

  var _stError = useState(null)
  var error = _stError[0]
  var setError = _stError[1]

  var _stExpanded = useState(null)
  var expandedId = _stExpanded[0]
  var setExpandedId = _stExpanded[1]

  // Detail caches keyed by session id: detail payload, loading flag, error.
  var _stDetails = useState({})
  var details = _stDetails[0]
  var setDetails = _stDetails[1]
  var _stDetailLoading = useState({})
  var detailLoading = _stDetailLoading[0]
  var setDetailLoading = _stDetailLoading[1]
  var _stDetailError = useState({})
  var detailError = _stDetailError[0]
  var setDetailError = _stDetailError[1]

  // Bumped by the refresh button to force the list effect to re-run.
  var _stRefresh = useState(0)
  var refreshKey = _stRefresh[0]
  var setRefreshKey = _stRefresh[1]

  // ---- list fetch: re-runs on search / filter / refresh -----------------
  useEffect(
    function () {
      var cancelled = false
      setLoading(true)
      setError(null)
      var url = '/api/sessions?limit=' + PAGE_LIMIT + '&offset=0&q=' + encodeURIComponent(query)
      if (templateFilter) {
        url += '&template=' + encodeURIComponent(templateFilter)
      }
      fetch(url)
        .then(function (res) {
          if (!res.ok) throw new Error('GET /api/sessions failed: ' + res.status)
          return res.json()
        })
        .then(function (data) {
          if (cancelled) return
          setSessions(Array.isArray(data.sessions) ? data.sessions : [])
          setTotal(Number(data.total) || 0)
          setLoading(false)
        })
        .catch(function (err) {
          if (cancelled) return
          setError(err && err.message ? err.message : '加载历史失败')
          setLoading(false)
        })
      return function () {
        cancelled = true
      }
    },
    [query, templateFilter, refreshKey],
  )

  var fetchDetail = function (id) {
    setMapEntry(setDetailLoading, id, true)
    setMapEntry(setDetailError, id, null)
    fetch('/api/sessions/' + encodeURIComponent(id))
      .then(function (res) {
        if (!res.ok) throw new Error('GET /api/sessions/' + id + ' failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        setMapEntry(setDetailLoading, id, false)
        setMapEntry(setDetails, id, data)
      })
      .catch(function (err) {
        setMapEntry(setDetailLoading, id, false)
        setMapEntry(setDetailError, id, err && err.message ? err.message : '加载详情失败')
      })
  }

  var toggleDetail = function (id) {
    if (expandedId === id) {
      setExpandedId(null)
      return
    }
    setExpandedId(id)
    // Lazy-load the detail once; cached so re-expanding is instant.
    if (!details[id]) fetchDetail(id)
  }

  var handleDelete = function (id) {
    if (typeof window !== 'undefined' && typeof window.confirm === 'function') {
      if (!window.confirm('确定删除这场对话？')) return
    }
    fetch('/api/sessions/' + encodeURIComponent(id), { method: 'DELETE' })
      .then(function (res) {
        if (!res.ok) throw new Error('DELETE failed: ' + res.status)
        // Body is optional; tolerate empty 204-style responses.
        return res.json().catch(function () {
          return { ok: true }
        })
      })
      .then(function () {
        setSessions(
          sessions.filter(function (s) {
            return s.session_id !== id
          }),
        )
        setTotal(Math.max(0, total - 1))
        if (expandedId === id) setExpandedId(null)
        // Drop cached detail so a future re-fetch hits the API.
        setDetails(function (prev) {
          var next = Object.assign({}, prev)
          delete next[id]
          return next
        })
      })
      .catch(function (err) {
        setError('删除失败：' + (err && err.message ? err.message : err))
      })
  }

  var applySearch = function () {
    setQuery(searchText)
  }

  var onSearchKey = function (e) {
    if (e.key === 'Enter') applySearch()
  }

  var bumpRefresh = function () {
    setRefreshKey(function (k) {
      return k + 1
    })
  }

  // ---- detail block for a single session -------------------------------
  var renderDetail = function (s) {
    var id = s.session_id
    var detail = details[id]
    var dLoading = !!detailLoading[id]
    var dError = detailError[id]

    var inner
    if (dLoading) {
      inner = React.createElement('div', { style: mutedStyle }, '加载详情…')
    } else if (dError) {
      inner = React.createElement(
        'div',
        { style: { color: '#cf222e', fontSize: 13 } },
        '详情加载失败：' + dError,
      )
    } else {
      var events = transcriptToEvents(detail && detail.transcript)
      var transcriptEl =
        events.length === 0
          ? React.createElement('div', { style: mutedStyle }, '（无对话记录）')
          : React.createElement(DialogueStream, { events: events })
      var audioEl =
        detail && detail.audio_url
          ? React.createElement(
              'div',
              {
                style: {
                  marginTop: '0.75rem',
                  display: 'flex',
                  alignItems: 'center',
                  gap: '0.75rem',
                  flexWrap: 'wrap',
                },
              },
              React.createElement('audio', {
                controls: true,
                src: detail.audio_url,
                'data-testid': 'session-audio',
              }),
              React.createElement(
                'a',
                {
                  href: detail.audio_url,
                  download: 'opentalk-' + id + '.wav',
                  'data-testid': 'session-audio-download',
                },
                '下载语音',
              ),
            )
          : null
      inner = React.createElement(
        'div',
        null,
        transcriptEl,
        audioEl,
        React.createElement(TranscriptEditor, {
          sessionId: id,
          initialTranscript: detail && detail.transcript,
          onSaved: function () {
            fetchDetail(id)
          },
        }),
      )
    }

    return React.createElement(
      'div',
      {
        'data-testid': 'history-detail',
        'data-session-id': id,
        style: {
          marginTop: '0.5rem',
          padding: '0.75rem',
          background: '#fafbfc',
          border: '1px solid #eaeef2',
          borderRadius: 4,
        },
      },
      inner,
    )
  }

  // ---- list body -------------------------------------------------------
  var body
  if (loading && sessions.length === 0) {
    body = React.createElement('div', { 'data-testid': 'history-loading', style: mutedStyle }, '加载中…')
  } else if (sessions.length === 0) {
    body = React.createElement(
      'div',
      { 'data-testid': 'history-empty', style: mutedStyle },
      error ? '加载失败：' + error : '暂无历史会话',
    )
  } else {
    body = React.createElement(
      'div',
      { 'data-testid': 'history-list' },
      sessions.map(function (s) {
        var id = s.session_id
        var isExpanded = expandedId === id
        return React.createElement(
          'div',
          {
            key: id,
            'data-testid': 'history-item',
            'data-session-id': id,
            style: {
              borderBottom: '1px solid #eaeef2',
              padding: '0.5rem 0',
            },
          },
          React.createElement(
            'div',
            {
              onClick: function () {
                toggleDetail(id)
              },
              style: { display: 'flex', alignItems: 'center', gap: '0.75rem', cursor: 'pointer' },
            },
            React.createElement(
              'div',
              { style: { flex: '1 1 auto' } },
              React.createElement(
                'strong',
                { 'data-testid': 'history-item-topic' },
                s.topic || '(无话题)',
              ),
              React.createElement(
                'div',
                { style: { color: '#666', fontSize: 12, marginTop: 2 } },
                React.createElement('span', null, formatDate(s.created_at)),
                React.createElement('span', null, ' · 时长 ' + formatDuration(s.duration_seconds)),
                React.createElement('span', null, ' · 打断 ' + (s.interruption_count || 0)),
                s.has_audio ? React.createElement('span', null, ' · [有语音]') : null,
              ),
            ),
            React.createElement(
              'span',
              {
                style: {
                  fontSize: 12,
                  padding: '2px 8px',
                  background: '#eaeef2',
                  borderRadius: 10,
                },
              },
              s.template || '?',
            ),
            React.createElement(
              'button',
              {
                onClick: function (e) {
                  e.stopPropagation()
                  handleDelete(id)
                },
                style: dangerButtonStyle(),
                'data-testid': 'history-delete-button',
              },
              '删除',
            ),
          ),
          isExpanded ? renderDetail(s) : null,
        )
      }),
    )
  }

  return React.createElement(
    'div',
    {
      'data-testid': 'history-panel',
      style: {
        border: '1px solid #d0d7de',
        borderRadius: 6,
        padding: '1rem',
        background: '#fff',
      },
    },
    React.createElement(
      'h2',
      { style: { marginTop: 0, fontSize: 18 } },
      '会话历史',
      React.createElement(
        'span',
        { style: { color: '#888', fontSize: 13, fontWeight: 400, marginLeft: 8 } },
        '共 ' + total + ' 条',
      ),
    ),

    // Controls: search + template filter + refresh.
    React.createElement(
      'div',
      {
        style: {
          display: 'flex',
          gap: '0.5rem',
          alignItems: 'center',
          marginBottom: '0.75rem',
          flexWrap: 'wrap',
        },
      },
      React.createElement('input', {
        type: 'text',
        placeholder: '搜索话题…',
        value: searchText,
        onChange: function (e) {
          setSearchText(e.target.value)
        },
        onKeyDown: onSearchKey,
        style: { flex: '1 1 220px', padding: '6px 10px', fontSize: 14 },
        'data-testid': 'history-search-input',
      }),
      React.createElement(
        'button',
        {
          onClick: applySearch,
          style: primaryButtonStyle(),
          'data-testid': 'history-search-button',
        },
        '搜索',
      ),
      React.createElement(
        'select',
        {
          value: templateFilter,
          onChange: function (e) {
            setTemplateFilter(e.target.value)
          },
          style: { padding: '6px 10px', fontSize: 14 },
          'data-testid': 'history-template-filter',
        },
        templateOptions.map(function (t) {
          return React.createElement('option', { key: t.value, value: t.value }, t.label)
        }),
      ),
      React.createElement(
        'button',
        {
          onClick: bumpRefresh,
          style: defaultButtonStyle(),
          'data-testid': 'history-refresh-button',
        },
        '刷新',
      ),
    ),

    // Sticky error banner (shown alongside the list when a later op fails).
    error && sessions.length > 0
      ? React.createElement(
          'div',
          {
            'data-testid': 'history-error',
            style: {
              padding: '6px 10px',
              background: '#ffebe9',
              color: '#82071e',
              borderRadius: 4,
              marginBottom: '0.5rem',
              fontSize: 13,
            },
          },
          error,
        )
      : null,

    body,
  )
}

function primaryButtonStyle() {
  return {
    padding: '6px 14px',
    fontSize: 14,
    background: '#1f6feb',
    color: '#fff',
    border: 'none',
    borderRadius: 4,
    cursor: 'pointer',
  }
}

function defaultButtonStyle() {
  return {
    padding: '6px 14px',
    fontSize: 14,
    background: '#f6f8fa',
    color: '#333',
    border: '1px solid #d0d7de',
    borderRadius: 4,
    cursor: 'pointer',
  }
}

function dangerButtonStyle() {
  return {
    padding: '4px 10px',
    fontSize: 13,
    background: '#fff',
    color: '#cf222e',
    border: '1px solid #cf222e',
    borderRadius: 4,
    cursor: 'pointer',
  }
}
