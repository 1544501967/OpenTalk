import React, { useMemo, useState } from 'react'
import DialogueStream from './components/DialogueStream.jsx'
import ProviderConfig from './components/ProviderConfig.jsx'
import { useWebSocket } from './hooks/useWebSocket.js'

/**
 * Hardcoded default InterruptConfig (plan §4.5).
 *
 * Phase 2 will surface these in a settings panel; for P1.7 we ship a single
 * constant so the focus stays on the end-to-end dialogue flow.
 *
 * Field names are the authoritative ones from the plan §4.5 naming table and
 * match backend/app/config.py.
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

var TEMPLATES = [
  { value: 'host_guest', label: 'Host / Guest 主持 + 嘉宾' },
]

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
    reset()
    connect({
      type: 'start_session',
      topic: trimmed,
      template: template,
      config: DEFAULT_CONFIG,
      max_turns: maxTurns,
    })
  }

  var handleStop = function () {
    send({ type: 'stop_session' })
  }

  var handleReset = function () {
    close()
    reset()
  }

  var canStart = !isRunning && !sessionEnded && topic.trim().length > 0
  var transcriptUrl = sessionEnded ? sessionEnded.transcript_url : null

  return React.createElement(
    'div',
    { style: { fontFamily: 'system-ui, sans-serif', padding: '2rem', maxWidth: 900, margin: '0 auto' } },
    React.createElement('h1', { style: { marginTop: 0 } }, 'OpenTalk'),
    React.createElement('p', { style: { color: '#666' } }, 'Dual-agent emergent interview dialogue system.'),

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
        TEMPLATES.map(function (t) {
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

    // Provider config panel (collapsible).
    React.createElement(ProviderConfig, null),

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
  )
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
