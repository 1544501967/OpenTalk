import React, { useMemo, useState, useEffect, useRef } from 'react'
import DialogueStream from './components/DialogueStream.jsx'
import ProviderConfig from './components/ProviderConfig.jsx'
import TtsProviderConfig from './components/TtsProviderConfig.jsx'
import ConfigPanel from './components/ConfigPanel.jsx'
import HistoryPanel from './components/HistoryPanel.jsx'
import TranscriptEditor from './components/TranscriptEditor.jsx'
import VideoConfig from './components/VideoConfig.jsx'
import { useWebSocket } from './hooks/useWebSocket.js'

/**
 * Hardcoded default InterruptConfig (plan §4.5).
 *
 * Field names are the authoritative ones from the plan §4.5 naming table and
 * match backend/app/config.py. P2.2 surfaces these in the ConfigPanel UI;
 * this object seeds both the panel and the `start_session` payload.
 */
var DEFAULT_CONFIG = {
  interrupt_frequency: 0.3,
  candidate_rules: {
    question_mark: true,
    rhetorical_question: true,
    topic_transition: true,
    long_monologue: true,
    keyword_trigger: false,
  },
  judge_temperature: 0.3,
  max_consecutive_interruptions: 2,
  min_turn_sentences: 1,
  max_monologue_sentences: 8,
  cooldown_sentences: 2,
}

// Debounce window for pushing update_config frames while a session runs.
// Tight enough to feel live, loose enough to avoid flooding the WS on
// slider drags.
var UPDATE_CONFIG_DEBOUNCE_MS = 300

// TTS async-job polling interval (plan §12 R2). The synthesize POST returns
// a job_id immediately; the client polls GET /api/tts/jobs/{job_id} on this
// cadence until status is "done" or "failed".
var TTS_POLL_INTERVAL_MS = 2000

function cloneConfig(cfg) {
  return {
    interrupt_frequency: cfg.interrupt_frequency,
    candidate_rules: Object.assign({}, cfg.candidate_rules),
    judge_temperature: cfg.judge_temperature,
    max_consecutive_interruptions: cfg.max_consecutive_interruptions,
    min_turn_sentences: cfg.min_turn_sentences,
    max_monologue_sentences: cfg.max_monologue_sentences,
    cooldown_sentences: cfg.cooldown_sentences,
  }
}

var TEMPLATES = [
  { value: 'host_guest', label: 'Host / Guest 主持 + 嘉宾' },
]

// Default template-fetch implementation. Allow tests to inject a stub via
// window.__TEMPLATES_FETCH__ (so we don't need to plumb fetchImpl through
// every prop of App). The stub returns a Promise resolving to the same
// shape as the real GET /api/templates response: { templates: [{id,name,description}] }.
function fetchTemplatesImpl() {
  if (typeof window !== 'undefined' && typeof window.__TEMPLATES_FETCH__ === 'function') {
    return window.__TEMPLATES_FETCH__()
  }
  return fetch('/api/templates').then(function (res) {
    if (!res.ok) throw new Error('GET /api/templates failed: ' + res.status)
    return res.json()
  })
}

// Map a template item ({id,name,description}) to a {value,label} option.
// Prefer the human-readable name; fall back to id.
function templateToOption(item) {
  return { value: item.id, label: item.name || item.id }
}

function lastEvent(events, type) {
  for (var i = events.length - 1; i >= 0; i--) {
    if (events[i] && events[i].type === type) return events[i]
  }
  return null
}

export default function App() {
  var _useState = useState('')
  var topic = _useState[0]
  var setTopic = _useState[1]

  var _useState2 = useState('host_guest')
  var template = _useState2[0]
  var setTemplate = _useState2[1]

  var _useState3 = useState(10)
  var maxTurns = _useState3[0]
  var setMaxTurns = _useState3[1]

  // P2.2: live InterruptConfig state. Initialized from DEFAULT_CONFIG;
  // ConfigPanel edits flow back here, and the running session gets the
  // latest snapshot via `update_config` WS events.
  var _useState4 = useState(cloneConfig(DEFAULT_CONFIG))
  var config = _useState4[0]
  var setConfig = _useState4[1]

  // Debounce timer ref for update_config pushes. Reset on every edit.
  var updateConfigTimerRef = useRef(null)

  // P3.1: template dropdown options, populated from GET /api/templates on
  // mount. Falls back to the hardcoded TEMPLATES list (host_guest only) if
  // the API is unreachable so the app still works in degraded mode.
  var _useStateTemplates = useState(TEMPLATES)
  var templates = _useStateTemplates[0]
  var setTemplates = _useStateTemplates[1]

  // P3.3: top-level view switch between the live dialogue workspace and the
  // session history browser. Defaults to 'chat' so the existing flow and
  // tests are unchanged; HistoryPanel only mounts when 'history' is open,
  // keeping the default view free of the /api/sessions fetch.
  var _useStateView = useState('chat')
  var view = _useStateView[0]
  var setView = _useStateView[1]

  // TTS synthesis state (plan §12 R2 async job). Lifecycle:
  //   idle → synthesizing (POST accepted, polling) → done | failed
  var _useStateTts = useState('idle')
  var ttsState = _useStateTts[0]
  var setTtsState = _useStateTts[1]

  var _useStateTtsError = useState(null)
  var ttsError = _useStateTtsError[0]
  var setTtsError = _useStateTtsError[1]

  var _useStateTtsWarnings = useState([])
  var ttsWarnings = _useStateTtsWarnings[0]
  var setTtsWarnings = _useStateTtsWarnings[1]

  var _useStateTtsAudio = useState(null)
  var ttsAudioUrl = _useStateTtsAudio[0]
  var setTtsAudioUrl = _useStateTtsAudio[1]

  // Polling timer + a generation counter used to invalidate in-flight
  // requests when a new synthesis or a reset supersedes the previous one.
  var ttsTimerRef = useRef(null)
  var ttsGenRef = useRef(0)
  var ttsDownloadRef = useRef(null)

  // Reset all TTS UI state and cancel any pending poll. Used when a new
  // session starts or the transcript area is cleared.
  var resetTts = function () {
    if (ttsTimerRef.current) {
      clearTimeout(ttsTimerRef.current)
      ttsTimerRef.current = null
    }
    ttsGenRef.current = ttsGenRef.current + 1
    setTtsState('idle')
    setTtsError(null)
    setTtsWarnings([])
    setTtsAudioUrl(null)
  }

  useEffect(function () {
    var cancelled = false
    fetchTemplatesImpl()
      .then(function (data) {
        if (cancelled) return
        var items = (data && data.templates) || []
        if (!items.length) return
        var next = items.map(templateToOption)
        // Preserve the current selection if it still exists; otherwise
        // fall back to the first option returned by the API.
        var stillPresent = next.some(function (t) {
          return t.value === template
        })
        setTemplates(next)
        if (!stillPresent && next.length > 0) {
          setTemplate(next[0].value)
        }
      })
      .catch(function () {
        // Network / API error: keep the hardcoded fallback list.
      })
    return function () {
      cancelled = true
    }
  }, [])

  var ws = useWebSocket()
  var connected = ws.connected
  var events = ws.events
  var error = ws.error
  var send = ws.send
  var connect = ws.connect
  var close = ws.close
  var reset = ws.reset

  var sessionStarted = useMemo(function () {
    return lastEvent(events, 'session_started')
  }, [events])
  var sessionEnded = useMemo(function () {
    return lastEvent(events, 'session_ended')
  }, [events])

  var isRunning = !!sessionStarted && !sessionEnded

  var currentSpeaker = useMemo(function () {
    for (var i = events.length - 1; i >= 0; i--) {
      var ev = events[i]
      if (!ev) continue
      if (ev.type === 'turn_started') return ev.speaker
      if (ev.type === 'session_ended') return null
      if (ev.type === 'turn_ended' && i === events.length - 1) {
        // Speaker just finished; turn may continue to other agent.
        return null
      }
    }
    return null
  }, [events])

  var interruptionCount = useMemo(function () {
    return events.filter(function (e) {
      return e && e.type === 'interruption'
    }).length
  }, [events])

  var handleStart = function () {
    var trimmed = topic.trim()
    if (!trimmed) {
      // Topic is required; refuse to start without one.
      return
    }
    resetTts()
    reset()
    connect({
      type: 'start_session',
      topic: trimmed,
      template: template,
      config: cloneConfig(config),
      max_turns: maxTurns,
    })
  }

  var handleStop = function () {
    send({ type: 'stop_session' })
  }

  var handleReset = function () {
    close()
    reset()
    resetTts()
  }

  // P2.2: ConfigPanel change handler. Behavior depends on session state:
  //   * idle / ended  → only update local state (will be sent on next start)
  //   * running       → update local state AND schedule a debounced
  //                     `update_config` WS push so the live session picks
  //                     up the new tuning without flooding the socket.
  var handleConfigChange = function (nextConfig) {
    setConfig(nextConfig)
  }

  // Debounced push of update_config while a session is running.
  // Reschedules on every config edit so slider drags coalesce.
  useEffect(
    function () {
      if (!isRunning) {
        // Clear any pending timer if the session just ended.
        if (updateConfigTimerRef.current) {
          clearTimeout(updateConfigTimerRef.current)
          updateConfigTimerRef.current = null
        }
        return
      }
      if (updateConfigTimerRef.current) {
        clearTimeout(updateConfigTimerRef.current)
      }
      var timer = setTimeout(function () {
        updateConfigTimerRef.current = null
        send({ type: 'update_config', config: cloneConfig(config) })
      }, UPDATE_CONFIG_DEBOUNCE_MS)
      updateConfigTimerRef.current = timer
    },
    [config, isRunning, send],
  )

  // Cleanup any pending debounce timer on unmount.
  useEffect(function () {
    return function () {
      if (updateConfigTimerRef.current) {
        clearTimeout(updateConfigTimerRef.current)
        updateConfigTimerRef.current = null
      }
    }
  }, [])

  // TTS download trigger: once the job resolves with an audio_url, click the
  // hidden anchor to prompt the browser download. Runs after the anchor is
  // committed so the ref is attached.
  useEffect(function () {
    if (ttsAudioUrl && ttsDownloadRef.current) {
      ttsDownloadRef.current.click()
    }
  }, [ttsAudioUrl])

  // Cancel any in-flight TTS poll when the component unmounts.
  useEffect(function () {
    return function () {
      if (ttsTimerRef.current) {
        clearTimeout(ttsTimerRef.current)
        ttsTimerRef.current = null
      }
    }
  }, [])

  // Poll GET /api/tts/jobs/{job_id} until the job is done or failed. `gen`
  // invalidates stale responses if a newer synthesis / reset supersedes it.
  var ttsPollOnce = function (jobId, gen) {
    fetch('/api/tts/jobs/' + jobId)
      .then(function (res) {
        if (!res.ok) throw new Error('GET /api/tts/jobs failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        if (gen !== ttsGenRef.current) return
        var status = data && data.status
        if (status === 'done') {
          ttsTimerRef.current = null
          setTtsWarnings(Array.isArray(data.warnings) ? data.warnings : [])
          setTtsError(null)
          setTtsAudioUrl(data.audio_url || null)
          setTtsState('done')
        } else if (status === 'failed') {
          ttsTimerRef.current = null
          setTtsError('语音合成失败，请稍后重试')
          setTtsState('failed')
        } else {
          // pending → schedule the next poll
          ttsTimerRef.current = setTimeout(function () {
            ttsPollOnce(jobId, gen)
          }, TTS_POLL_INTERVAL_MS)
        }
      })
      .catch(function (err) {
        if (gen !== ttsGenRef.current) return
        ttsTimerRef.current = null
        setTtsState('failed')
        setTtsError(err && err.message ? err.message : '轮询合成状态失败')
      })
  }

  // Kick off synthesis: POST the session, then poll the returned job.
  var handleSynthesize = function () {
    var sid = sessionEnded && sessionEnded.session_id
    if (!sid || ttsState === 'synthesizing') return
    // resetTts cancels any prior poll and bumps the generation counter; the
    // captured gen then invalidates stale responses from this run onward.
    resetTts()
    var gen = ttsGenRef.current
    setTtsState('synthesizing')
    fetch('/api/tts/' + sid, { method: 'POST' })
      .then(function (res) {
        if (!res.ok) throw new Error('POST /api/tts failed: ' + res.status)
        return res.json()
      })
      .then(function (data) {
        if (gen !== ttsGenRef.current) return
        var jobId = data && data.job_id
        if (!jobId) throw new Error('未返回 job_id')
        ttsPollOnce(jobId, gen)
      })
      .catch(function (err) {
        if (gen !== ttsGenRef.current) return
        setTtsState('failed')
        setTtsError(err && err.message ? err.message : '提交语音合成失败')
      })
  }

  var canStart = !isRunning && !sessionEnded && topic.trim().length > 0
  var transcriptUrl = sessionEnded ? sessionEnded.transcript_url : null
  var ttsSynthesizing = ttsState === 'synthesizing'
  var ttsShowSilenceWarning = ttsWarnings.indexOf('high_silence_ratio') !== -1

  return React.createElement(
    'div',
    { style: { fontFamily: 'system-ui, sans-serif', padding: '2rem', maxWidth: 900, margin: '0 auto' } },
    React.createElement('h1', { style: { marginTop: 0 } }, 'OpenTalk'),
    React.createElement('p', { style: { color: '#666' } }, 'Dual-agent emergent interview dialogue system.'),

    // P3.3: view tabs — switch between the live dialogue workspace and the
    // session history browser.
    React.createElement(
      'div',
      { style: { display: 'flex', gap: '0.25rem', marginBottom: '1rem' } },
      React.createElement('button', {
        onClick: function () {
          setView('chat')
        },
        style: tabStyle(view === 'chat'),
        'data-testid': 'tab-chat',
      }, '对话'),
      React.createElement('button', {
        onClick: function () {
          setView('history')
        },
        style: tabStyle(view === 'history'),
        'data-testid': 'tab-history',
      }, '历史'),
    ),

    // Top: topic + template + start/stop
    React.createElement(
      'div',
      { style: { display: 'flex', gap: '0.5rem', alignItems: 'center', marginBottom: '1rem', flexWrap: 'wrap' } },
      React.createElement('input', {
        type: 'text',
        placeholder: '对话话题，例如：AI 会取代程序员吗？',
        value: topic,
        onChange: function (e) {
          setTopic(e.target.value)
        },
        disabled: isRunning,
        style: { flex: '1 1 320px', padding: '8px 10px', fontSize: 14 },
        'data-testid': 'topic-input',
      }),
      React.createElement(
        'select',
        {
          value: template,
          onChange: function (e) {
            setTemplate(e.target.value)
          },
          disabled: isRunning,
          style: { padding: '8px 10px', fontSize: 14 },
          'data-testid': 'template-select',
        },
        templates.map(function (t) {
          return React.createElement('option', { key: t.value, value: t.value }, t.label)
        }),
      ),
      React.createElement(
        'label',
        {
          style: { display: 'flex', alignItems: 'center', gap: 4, fontSize: 14, color: '#666' },
          'data-testid': 'max-turns-label',
        },
        '最大轮次',
        React.createElement('input', {
          type: 'number',
          min: 1,
          max: 50,
          value: maxTurns,
          onChange: function (e) {
            setMaxTurns(Number(e.target.value) || 10)
          },
          disabled: isRunning,
          style: { width: 64, padding: '8px 6px', fontSize: 14 },
          'data-testid': 'max-turns-input',
        }),
      ),
      isRunning
        ? React.createElement(
            'button',
            {
              onClick: handleStop,
              style: buttonStyle('#cf222e'),
              'data-testid': 'stop-button',
            },
            '停止',
          )
        : React.createElement(
            'button',
            {
              onClick: handleStart,
              disabled: !canStart,
              style: buttonStyle('#1f6feb', !canStart),
              'data-testid': 'start-button',
            },
            sessionEnded ? '重新开始' : '启动会话',
          ),
      sessionEnded
        ? React.createElement(
            'button',
            {
              onClick: handleReset,
              style: buttonStyle('#6e7781'),
              'data-testid': 'reset-button',
            },
            '清空',
          )
        : null,
    ),

    // Status bar
    React.createElement(
      'div',
      {
        style: {
          padding: '6px 10px',
          background: '#f6f8fa',
          borderRadius: 4,
          marginBottom: '0.5rem',
          fontSize: 13,
          display: 'flex',
          gap: '1.5rem',
          alignItems: 'center',
        },
        'data-testid': 'status-bar',
      },
      React.createElement('span', null, '连接: ', connected ? '已连接' : '未连接'),
      React.createElement('span', null, '当前发言: ', currentSpeaker || '—'),
      React.createElement('span', null, '打断次数: ', interruptionCount),
      error
        ? React.createElement('span', { style: { color: '#cf222e' } }, '错误: ', error.message || JSON.stringify(error))
        : null,
    ),

    // Transcript download after session_ended
    transcriptUrl
      ? React.createElement(
          'div',
          { style: { margin: '0.5rem 0', padding: '8px 10px', background: '#ddf4ff', borderRadius: 4 } },
          React.createElement(
            'a',
            { href: transcriptUrl, target: '_blank', rel: 'noreferrer', 'data-testid': 'transcript-link' },
            '下载 transcript JSON',
          ),
        )
      : null,

    // TTS synthesis (plan §12 R2 async job): shown only after the session
    // ends. POST → job_id → poll until done → hidden anchor downloads wav.
    sessionEnded
      ? React.createElement(
          'div',
          {
            style: {
              margin: '0.5rem 0',
              padding: '8px 10px',
              background: '#fff8c5',
              borderRadius: 4,
              display: 'flex',
              gap: '0.75rem',
              alignItems: 'center',
              flexWrap: 'wrap',
            },
            'data-testid': 'tts-section',
          },
          React.createElement(
            'button',
            {
              onClick: handleSynthesize,
              disabled: ttsSynthesizing,
              style: buttonStyle('#8250df', ttsSynthesizing),
              'data-testid': 'tts-button',
            },
            ttsSynthesizing ? '合成中…' : '合成语音',
          ),
          ttsState === 'failed' && ttsError
            ? React.createElement(
                'span',
                { style: { color: '#cf222e', fontSize: 13 }, 'data-testid': 'tts-error' },
                ttsError,
              )
            : null,
          ttsAudioUrl
            ? React.createElement('a', {
                ref: ttsDownloadRef,
                href: ttsAudioUrl,
                download: 'opentalk-tts.wav',
                style: { display: 'none' },
                'data-testid': 'tts-download-link',
              })
            : null,
        )
      : null,

    // Transcript text editor (manual segment fix-up): shown after the session
    // ends, alongside the TTS button. key forces a fresh mount per session so
    // the load state resets between conversations.
    sessionEnded && sessionEnded.session_id
      ? React.createElement(TranscriptEditor, {
          key: sessionEnded.session_id,
          sessionId: sessionEnded.session_id,
        })
      : null,

    // Podcast video (CD turntable + subtitles): shown after the session ends,
    // needs the synthesized audio. Reuses the same sessionEnded gate.
    sessionEnded && sessionEnded.session_id
      ? React.createElement(VideoConfig, {
          key: 'video-' + sessionEnded.session_id,
          sessionId: sessionEnded.session_id,
        })
      : null,

    // Silence-ratio warning banner: the backend sets warnings to
    // ["high_silence_ratio"] when too many segments fell back to silence.
    ttsShowSilenceWarning
      ? React.createElement(
          'div',
          {
            style: {
              margin: '0.5rem 0',
              padding: '8px 10px',
              background: '#ffebe9',
              borderRadius: 4,
              color: '#82071e',
              fontSize: 13,
            },
            'data-testid': 'tts-warnings-banner',
          },
          '部分句段合成失败，音质可能下降',
        )
      : null,

    // Provider config panel (collapsible).
    React.createElement(ProviderConfig, null),
    React.createElement(TtsProviderConfig, null),

    // P2.2: InterruptConfig panel — local state seed for start_session,
    // live update_config push while running.
    React.createElement(ConfigPanel, {
      config: config,
      onChange: handleConfigChange,
      'data-testid': 'app-config-panel',
    }),

    // Main dialogue area
    React.createElement(
      'div',
      {
        style: {
          border: '1px solid #d0d7de',
          borderRadius: 6,
          padding: '1rem',
          minHeight: 300,
          background: '#fff',
        },
      },
      React.createElement(DialogueStream, { events: events }),
    ),

    // P3.3: session history browser. Toggled by the 对话/历史 tabs above;
    // mounted on demand so the /api/sessions fetch only fires when the user
    // opens the history view.
    view === 'history'
      ? React.createElement(
          'div',
          { style: { marginTop: '1rem' } },
          React.createElement(HistoryPanel, { key: 'history-panel' }),
        )
      : null,
  )
}

function tabStyle(active) {
  return {
    padding: '6px 14px',
    fontSize: 14,
    background: active ? '#1f6feb' : '#f6f8fa',
    color: active ? '#fff' : '#333',
    border: '1px solid #d0d7de',
    borderRadius: 4,
    cursor: 'pointer',
  }
}

function buttonStyle(bg, disabled) {
  return {
    padding: '8px 14px',
    fontSize: 14,
    background: disabled ? '#aaa' : bg,
    color: '#fff',
    border: 'none',
    borderRadius: 4,
    cursor: disabled ? 'not-allowed' : 'pointer',
  }
}
