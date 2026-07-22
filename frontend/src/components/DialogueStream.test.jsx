import { describe, it, expect } from 'vitest'
import React from 'react'
import { render, cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

import DialogueStream, { buildRenderItems } from './DialogueStream.jsx'

// Mock event sequence mirroring plan §4.3:
//   session_started -> turn_started A -> sentence x2
//   -> interruption (B cuts in) -> turn_ended { interrupted: true }
//   -> turn_started B -> sentence x1 -> session_ended
var MOCK_EVENTS = [
  { type: 'session_started', session_id: 's1', agents: ['agent_a', 'agent_b'] },
  { type: 'turn_started', speaker: 'agent_a', role: 'host' },
  { type: 'sentence', speaker: 'agent_a', segment_order: 0, text: '大家好，欢迎来到本期节目。' },
  { type: 'sentence', speaker: 'agent_a', segment_order: 1, text: '今天我们来聊聊 AI 是否会取代程序员。' },
  { type: 'interruption', by: 'agent_b', target: 'agent_a', at_message: 'm1', at_segment: 1, reason: 'eager_to_answer' },
  { type: 'turn_ended', speaker: 'agent_a', interrupted: true, dropped_segments: 2 },
  { type: 'turn_started', speaker: 'agent_b', role: 'guest' },
  { type: 'sentence', speaker: 'agent_b', segment_order: 0, text: '抱歉打断，我有不同看法。' },
  { type: 'session_ended', session_id: 's1', transcript_url: '/api/transcripts/s1.json' },
]

afterEach(function () {
  cleanup()
})

describe('buildRenderItems', function () {
  it('keeps sentence order and tags speaker', function () {
    var items = buildRenderItems(MOCK_EVENTS)
    var sentences = items.filter(function (it) {
      return it.kind === 'sentence'
    })
    expect(sentences.length).toBe(3)
    expect(sentences[0].speaker).toBe('agent_a')
    expect(sentences[0].text).toContain('大家好')
    expect(sentences[1].speaker).toBe('agent_a')
    expect(sentences[2].speaker).toBe('agent_b')
  })

  it('emits an interruption item from the explicit interruption event', function () {
    var items = buildRenderItems(MOCK_EVENTS)
    var interruptions = items.filter(function (it) {
      return it.kind === 'interruption'
    })
    expect(interruptions.length).toBe(1)
    expect(interruptions[0].by).toBe('agent_b')
    expect(interruptions[0].target).toBe('agent_a')
    expect(interruptions[0].synthesized).toBe(false)
  })

  it('does not duplicate an interruption when an explicit event precedes turn_ended', function () {
    var items = buildRenderItems(MOCK_EVENTS)
    var interruptions = items.filter(function (it) {
      return it.kind === 'interruption'
    })
    expect(interruptions.length).toBe(1)
  })

  it('synthesizes an interruption divider when only turn_ended.interrupted is present', function () {
    var eventsWithoutExplicit = MOCK_EVENTS.filter(function (e) {
      return e.type !== 'interruption'
    })
    var items = buildRenderItems(eventsWithoutExplicit)
    var interruptions = items.filter(function (it) {
      return it.kind === 'interruption'
    })
    expect(interruptions.length).toBe(1)
    expect(interruptions[0].synthesized).toBe(true)
    expect(interruptions[0].target).toBe('agent_a')
  })

  it('ignores malformed events', function () {
    var items = buildRenderItems([null, { type: 'unknown' }, 'string'])
    expect(items.length).toBe(0)
  })
})

describe('DialogueStream component', function () {
  it('renders each sentence in its own div with the correct speaker color', function () {
    var container = render(React.createElement(DialogueStream, { events: MOCK_EVENTS })).container
    var sentences = container.querySelectorAll('[data-kind="sentence"]')
    expect(sentences.length).toBe(3)

    var a = container.querySelectorAll('[data-speaker="agent_a"]')
    var b = container.querySelectorAll('[data-speaker="agent_b"]')
    expect(a.length).toBe(2)
    expect(b.length).toBe(1)

    // Distinct colors per speaker.
    expect(a[0].style.color).not.toBe(b[0].style.color)
  })

  it('renders sentences in chronological order', function () {
    var container = render(React.createElement(DialogueStream, { events: MOCK_EVENTS })).container
    var sentences = container.querySelectorAll('[data-kind="sentence"]')
    expect(sentences[0].textContent).toContain('大家好')
    expect(sentences[1].textContent).toContain('今天我们')
    expect(sentences[2].textContent).toContain('抱歉打断')
  })

  it('renders a labeled interruption divider', function () {
    var container = render(React.createElement(DialogueStream, { events: MOCK_EVENTS })).container
    var divider = container.querySelector('[data-kind="interruption"]')
    expect(divider).not.toBeNull()
    expect(divider.getAttribute('data-by')).toBe('agent_b')
    expect(divider.getAttribute('data-target')).toBe('agent_a')
    expect(divider.textContent).toContain('打断')
    expect(divider.textContent).toContain('B') // [B 打断]
    expect(divider.textContent).toContain('eager_to_answer')
  })

  it('shows placeholder when no events are supplied', function () {
    var container = render(React.createElement(DialogueStream, { events: [] })).container
    expect(container.textContent).toContain('等待对话开始')
  })

  it('renders incremental events as they arrive', function () {
    // slice(0, 4) -> session_started, turn_started, 2 sentences, no interruption.
    var _render = render(React.createElement(DialogueStream, { events: MOCK_EVENTS.slice(0, 4) }))
    var rerender = _render.rerender
    var container1 = _render.container
    expect(container1.querySelectorAll('[data-kind="sentence"]').length).toBe(2)
    expect(container1.querySelector('[data-kind="interruption"]')).toBeNull()

    // slice(0, 7) -> adds interruption + turn_ended + turn_started B; 2 sentences still.
    rerender(React.createElement(DialogueStream, { events: MOCK_EVENTS.slice(0, 7) }))
    expect(_render.container.querySelectorAll('[data-kind="sentence"]').length).toBe(2)
    expect(_render.container.querySelector('[data-kind="interruption"]')).not.toBeNull()

    // Full stream -> one more sentence from agent_b.
    rerender(React.createElement(DialogueStream, { events: MOCK_EVENTS }))
    expect(_render.container.querySelectorAll('[data-kind="sentence"]').length).toBe(3)
  })

  it('colors arbitrary speaker ids distinctly (e.g. replayed host/guest)', function () {
    // Saved transcripts use role ids (host/guest) instead of agent_a/agent_b.
    // Both must get a non-default, distinct color so replay stays legible.
    var events = [
      { type: 'sentence', speaker: 'host', text: '主持人发言。' },
      { type: 'sentence', speaker: 'guest', text: '嘉宾回应。' },
    ]
    var container = render(React.createElement(DialogueStream, { events: events })).container
    var host = container.querySelector('[data-speaker="host"]')
    var guest = container.querySelector('[data-speaker="guest"]')
    expect(host).not.toBeNull()
    expect(guest).not.toBeNull()
    // Neither falls back to the old gray default.
    expect(host.style.color).not.toBe('#333')
    expect(guest.style.color).not.toBe('#333')
    // Distinct hues.
    expect(host.style.color).not.toBe(guest.style.color)
  })
})
