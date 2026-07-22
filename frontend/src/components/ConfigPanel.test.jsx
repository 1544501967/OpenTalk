import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, cleanup, fireEvent, waitFor } from '@testing-library/react'

import ConfigPanel, {
  RULE_ENTRIES,
  defaultInterruptConfig,
} from './ConfigPanel.jsx'

afterEach(function () {
  cleanup()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

function renderPanel(props) {
  var cfg = (props && props.config) || defaultInterruptConfig()
  var onChange = (props && props.onChange) || function () {}
  var disabled = !!(props && props.disabled)
  var container = render(
    React.createElement(ConfigPanel, {
      config: cfg,
      onChange: onChange,
      disabled: disabled,
    }),
  ).container
  return container
}

describe('defaultInterruptConfig', function () {
  it('returns an object with every InterruptConfig field', function () {
    var cfg = defaultInterruptConfig()
    expect(cfg.interrupt_frequency).toBe(0.3)
    expect(cfg.judge_temperature).toBe(0.3)
    expect(cfg.max_consecutive_interruptions).toBe(2)
    expect(cfg.min_turn_sentences).toBe(1)
    expect(cfg.max_monologue_sentences).toBe(8)
    expect(cfg.cooldown_sentences).toBe(2)
  })

  it('returns a fresh candidate_rules dict each call (no shared mutation)', function () {
    var a = defaultInterruptConfig()
    var b = defaultInterruptConfig()
    a.candidate_rules.question_mark = false
    expect(b.candidate_rules.question_mark).toBe(true)
  })
})

describe('ConfigPanel render', function () {
  beforeEach(function () {
    cleanup()
  })

  it('renders all documented candidate-rule toggles', function () {
    var container = renderPanel()
    RULE_ENTRIES.forEach(function (entry) {
      var el = container.querySelector(
        '[data-testid="cfg-rule-' + entry.key + '"]',
      )
      expect(el).not.toBeNull()
      expect(el.type).toBe('checkbox')
    })
  })

  it('renders every numeric / slider control', function () {
    var container = renderPanel()
    var ids = [
      'cfg-interrupt_frequency',
      'cfg-judge_temperature',
      'cfg-max_consecutive_interruptions',
      'cfg-min_turn_sentences',
      'cfg-max_monologue_sentences',
      'cfg-cooldown_sentences',
    ]
    ids.forEach(function (id) {
      expect(container.querySelector('[data-testid="' + id + '"]')).not.toBeNull()
    })
  })

  it('reflects the provided config on the controls', function () {
    var cfg = defaultInterruptConfig()
    cfg.interrupt_frequency = 0.65
    cfg.judge_temperature = 1.2
    cfg.max_consecutive_interruptions = 4
    cfg.min_turn_sentences = 3
    cfg.max_monologue_sentences = 12
    cfg.cooldown_sentences = 5
    cfg.candidate_rules.question_mark = false
    cfg.candidate_rules.keyword_trigger = true

    var container = renderPanel({ config: cfg })
    expect(
      Number(container.querySelector('[data-testid="cfg-interrupt_frequency"]').value),
    ).toBeCloseTo(0.65, 5)
    expect(
      Number(container.querySelector('[data-testid="cfg-judge_temperature"]').value),
    ).toBeCloseTo(1.2, 5)
    expect(
      container.querySelector('[data-testid="cfg-max_consecutive_interruptions"]').value,
    ).toBe('4')
    expect(
      container.querySelector('[data-testid="cfg-min_turn_sentences"]').value,
    ).toBe('3')
    expect(
      container.querySelector('[data-testid="cfg-max_monologue_sentences"]').value,
    ).toBe('12')
    expect(
      container.querySelector('[data-testid="cfg-cooldown_sentences"]').value,
    ).toBe('5')
    expect(
      container.querySelector('[data-testid="cfg-rule-question_mark"]').checked,
    ).toBe(false)
    expect(
      container.querySelector('[data-testid="cfg-rule-keyword_trigger"]').checked,
    ).toBe(true)
  })

  it('disables every control when disabled=true', function () {
    var container = renderPanel({ disabled: true })
    var ids = [
      'cfg-interrupt_frequency',
      'cfg-judge_temperature',
      'cfg-max_consecutive_interruptions',
      'cfg-min_turn_sentences',
      'cfg-max_monologue_sentences',
      'cfg-cooldown_sentences',
      'cfg-rule-question_mark',
      'cfg-rule-keyword_trigger',
    ]
    ids.forEach(function (id) {
      expect(
        container.querySelector('[data-testid="' + id + '"]').disabled,
      ).toBe(true)
    })
  })
})

describe('ConfigPanel interaction → onChange', function () {
  beforeEach(function () {
    cleanup()
  })

  it('emits a new config with updated interrupt_frequency on slider change', function () {
    var captured = null
    var container = renderPanel({
      onChange: function (next) {
        captured = next
      },
    })
    fireEvent.change(
      container.querySelector('[data-testid="cfg-interrupt_frequency"]'),
      { target: { value: '0.75' } },
    )
    expect(captured).not.toBeNull()
    expect(captured.interrupt_frequency).toBeCloseTo(0.75, 5)
    // Other fields preserved.
    expect(captured.judge_temperature).toBe(0.3)
    // Rules dict is carried over.
    expect(captured.candidate_rules.question_mark).toBe(true)
  })

  it('emits a new config with a toggled candidate_rule switch', function () {
    var captured = null
    var container = renderPanel({
      onChange: function (next) {
        captured = next
      },
    })
    var checkbox = container.querySelector(
      '[data-testid="cfg-rule-keyword_trigger"]',
    )
    expect(checkbox.checked).toBe(false)
    fireEvent.click(checkbox)
    expect(captured).not.toBeNull()
    expect(captured.candidate_rules.keyword_trigger).toBe(true)
    // Other rule switches preserved.
    expect(captured.candidate_rules.question_mark).toBe(true)
    expect(captured.candidate_rules.long_monologue).toBe(true)
  })

  it('emits a new config on judge_temperature slider change', function () {
    var captured = null
    var container = renderPanel({
      onChange: function (next) {
        captured = next
      },
    })
    fireEvent.change(
      container.querySelector('[data-testid="cfg-judge_temperature"]'),
      { target: { value: '1.5' } },
    )
    expect(captured.judge_temperature).toBeCloseTo(1.5, 5)
  })

  it('emits a new config on each numeric input change', function () {
    var captured = null
    var container = renderPanel({
      onChange: function (next) {
        captured = next
      },
    })
    fireEvent.change(
      container.querySelector('[data-testid="cfg-max_consecutive_interruptions"]'),
      { target: { value: '7' } },
    )
    expect(captured.max_consecutive_interruptions).toBe(7)

    fireEvent.change(
      container.querySelector('[data-testid="cfg-min_turn_sentences"]'),
      { target: { value: '2' } },
    )
    expect(captured.min_turn_sentences).toBe(2)

    fireEvent.change(
      container.querySelector('[data-testid="cfg-max_monologue_sentences"]'),
      { target: { value: '15' } },
    )
    expect(captured.max_monologue_sentences).toBe(15)

    fireEvent.change(
      container.querySelector('[data-testid="cfg-cooldown_sentences"]'),
      { target: { value: '4' } },
    )
    expect(captured.cooldown_sentences).toBe(4)
  })

  it('does not mutate the input config object', function () {
    var cfg = defaultInterruptConfig()
    var originalFreq = cfg.interrupt_frequency
    var container = renderPanel({ config: cfg })
    fireEvent.change(
      container.querySelector('[data-testid="cfg-interrupt_frequency"]'),
      { target: { value: '0.9' } },
    )
    // The caller's object is untouched — React state updates must be pure.
    expect(cfg.interrupt_frequency).toBe(originalFreq)
  })
})

describe('ConfigPanel integration with App.jsx update_config flow', function () {
  // The wiring "running session → send update_config" lives in App.jsx,
  // not in ConfigPanel. We verify the contract here at the panel level:
  // the panel just calls onChange with the next config; the parent
  // decides whether to send. The App-level integration is covered by
  // the dedicated App test (rendered with a mocked WebSocket).

  beforeEach(function () {
    cleanup()
  })

  it('exposes a stable onChange contract (Object, not scalar)', function () {
    var calls = []
    var container = renderPanel({
      onChange: function (next) {
        calls.push(next)
      },
    })
    fireEvent.change(
      container.querySelector('[data-testid="cfg-interrupt_frequency"]'),
      { target: { value: '0.4' } },
    )
    fireEvent.click(
      container.querySelector('[data-testid="cfg-rule-question_mark"]'),
    )
    expect(calls.length).toBe(2)
    calls.forEach(function (c) {
      expect(typeof c).toBe('object')
      expect(c).not.toBeNull()
      expect(Object.prototype.hasOwnProperty.call(c, 'interrupt_frequency')).toBe(true)
      expect(Object.prototype.hasOwnProperty.call(c, 'candidate_rules')).toBe(true)
    })
  })
})
