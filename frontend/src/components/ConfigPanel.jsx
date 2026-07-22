import React, { useState } from 'react'

/**
 * Candidate-rule metadata for the toggle list.
 *
 * Keys match `InterruptConfig.candidate_rules` in the backend
 * (app/config.py). The order here is the order the toggles render.
 */
export var RULE_ENTRIES = [
  { key: 'question_mark', label: '问号 (?) 触发候选' },
  { key: 'rhetorical_question', label: '反问句候选' },
  { key: 'topic_transition', label: '话题转换候选' },
  { key: 'long_monologue', label: '长独白候选' },
  { key: 'keyword_trigger', label: '关键词触发候选' },
]

/**
 * Default InterruptConfig used by the panel when no `config` is provided.
 * Mirrors `DEFAULT_CONFIG` in App.jsx and `InterruptConfig` defaults in
 * the backend (app/config.py).
 */
export function defaultInterruptConfig() {
  return {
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
}

/**
 * Round a frequency/temperature float for human-readable display.
 */
function formatFloat(value, digits) {
  var n = Number(value)
  if (isNaN(n)) return '—'
  return n.toFixed(digits || 2)
}

/**
 * Build a new config object with a single top-level field replaced.
 * Pure — does not mutate the input.
 */
function withField(config, key, value) {
  var next = Object.assign({}, config)
  next[key] = value
  return next
}

/**
 * Build a new config object with one candidate_rules switch toggled.
 * The rules dict is shallow-copied so React state updates stay immutably
 * detectable.
 */
function withRule(config, ruleKey, value) {
  var nextRules = Object.assign({}, config.candidate_rules || {})
  nextRules[ruleKey] = value
  return withField(config, 'candidate_rules', nextRules)
}

/**
 * Inline panel for editing the live InterruptConfig (plan P2.2).
 *
 * Phase 2 mirrors ProviderConfig's collapsible `<details>` style. All
 * controls call `props.onChange(newConfig)` — the parent decides whether
 * to keep the change local (session not started) or push it over the
 * WebSocket as an `update_config` event (session running).
 *
 * @param {Object} props
 * @param {Object} props.config
 *   Current InterruptConfig (shape matches `defaultInterruptConfig()`).
 * @param {function(Object): void} props.onChange
 *   Callback invoked with the next config object on every edit.
 * @param {boolean} [props.disabled=false]
 *   Disables every input (e.g. while a transition is in progress).
 * @param {boolean} [props.disabled=false]
 *   Reserved; kept in JSDoc twice by accident — see above.
 */
export default function ConfigPanel(props) {
  var config = (props && props.config) || defaultInterruptConfig()
  var onChange = (props && props.onChange) || function () {}
  var disabled = !!(props && props.disabled)

  // Local "collapsed-details-expanded" state mirrors how ProviderConfig
  // behaves (native <details>), and lets tests open the panel via click.
  var _useState = useState(true)
  var open = _useState[0]
  var setOpen = _useState[1]

  var updateField = function (key, value) {
    onChange(withField(config, key, value))
  }
  var updateRule = function (ruleKey, value) {
    onChange(withRule(config, ruleKey, value))
  }

  var rules = config.candidate_rules || {}
  var freqLabel = formatFloat(config.interrupt_frequency, 2)
  var tempLabel = formatFloat(config.judge_temperature, 2)

  var sectionStyle = {
    marginTop: '0.5rem',
    paddingTop: '0.5rem',
    borderTop: '1px dashed #d0d7de',
  }
  var labelStyle = {
    display: 'block',
    fontSize: 12,
    color: '#666',
    margin: '6px 0 2px',
  }
  var inputStyle = {
    padding: '6px 8px',
    fontSize: 13,
    width: '100%',
    boxSizing: 'border-box',
  }
  var numberInputStyle = Object.assign({}, inputStyle, { width: 80 })
  var rowStyle = {
    display: 'flex',
    alignItems: 'center',
    gap: 6,
    margin: '2px 0',
    fontSize: 13,
  }

  return React.createElement(
    'details',
    {
      open: open,
      onToggle: function (e) {
        setOpen(e.target.open)
      },
      'data-testid': 'config-panel',
      style: { marginBottom: '1rem' },
    },
    React.createElement(
      'summary',
      { style: { cursor: 'pointer', fontSize: 14, fontWeight: 600 } },
      '打断配置 (InterruptConfig)',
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
      // -------- 频率 --------
      React.createElement(
        'label',
        { style: labelStyle, htmlFor: 'cfg-interrupt_frequency' },
        '打断频率 (interrupt_frequency): ',
        React.createElement(
          'span',
          { 'data-testid': 'cfg-interrupt_frequency-value' },
          freqLabel,
        ),
      ),
      React.createElement('input', {
        id: 'cfg-interrupt_frequency',
        type: 'range',
        min: 0,
        max: 1,
        step: 0.05,
        value: Number(config.interrupt_frequency),
        onChange: function (e) {
          updateField('interrupt_frequency', Number(e.target.value))
        },
        disabled: disabled,
        'data-testid': 'cfg-interrupt_frequency',
        style: { width: '100%' },
      }),

      // -------- 候选规则 --------
      React.createElement(
        'div',
        { style: sectionStyle, 'data-testid': 'cfg-rules' },
        React.createElement('div', { style: labelStyle }, '候选规则 (candidate_rules)'),
        RULE_ENTRIES.map(function (entry) {
          var checked = !!rules[entry.key]
          return React.createElement(
            'label',
            {
              key: entry.key,
              style: rowStyle,
              'data-testid': 'cfg-rule-row-' + entry.key,
            },
            React.createElement('input', {
              type: 'checkbox',
              checked: checked,
              onChange: function (e) {
                updateRule(entry.key, e.target.checked)
              },
              disabled: disabled,
              'data-testid': 'cfg-rule-' + entry.key,
            }),
            React.createElement('span', null, entry.label),
          )
        }),
      ),

      // -------- 裁判温度 --------
      React.createElement(
        'div',
        { style: sectionStyle },
        React.createElement(
          'label',
          { style: labelStyle, htmlFor: 'cfg-judge_temperature' },
          '裁判温度 (judge_temperature): ',
          React.createElement(
            'span',
            { 'data-testid': 'cfg-judge_temperature-value' },
            tempLabel,
          ),
        ),
        React.createElement('input', {
          id: 'cfg-judge_temperature',
          type: 'range',
          min: 0,
          max: 2,
          step: 0.1,
          value: Number(config.judge_temperature),
          onChange: function (e) {
            updateField('judge_temperature', Number(e.target.value))
          },
          disabled: disabled,
          'data-testid': 'cfg-judge_temperature',
          style: { width: '100%' },
        }),
      ),

      // -------- 数字字段 --------
      React.createElement(
        'div',
        { style: sectionStyle },
        React.createElement('div', { style: labelStyle }, '发言长度与上限'),

        React.createElement(
          'label',
          { style: labelStyle, htmlFor: 'cfg-max_consecutive_interruptions' },
          '连续打断上限 (max_consecutive_interruptions)',
        ),
        React.createElement('input', {
          id: 'cfg-max_consecutive_interruptions',
          type: 'number',
          min: 0,
          value: Number(config.max_consecutive_interruptions),
          onChange: function (e) {
            updateField(
              'max_consecutive_interruptions',
              Number(e.target.value) || 0,
            )
          },
          disabled: disabled,
          'data-testid': 'cfg-max_consecutive_interruptions',
          style: numberInputStyle,
        }),

        React.createElement(
          'label',
          { style: labelStyle, htmlFor: 'cfg-min_turn_sentences' },
          '最小发言句数 (min_turn_sentences)',
        ),
        React.createElement('input', {
          id: 'cfg-min_turn_sentences',
          type: 'number',
          min: 1,
          value: Number(config.min_turn_sentences),
          onChange: function (e) {
            updateField('min_turn_sentences', Number(e.target.value) || 1)
          },
          disabled: disabled,
          'data-testid': 'cfg-min_turn_sentences',
          style: numberInputStyle,
        }),

        React.createElement(
          'label',
          { style: labelStyle, htmlFor: 'cfg-max_monologue_sentences' },
          '单轮最大句数 (max_monologue_sentences)',
        ),
        React.createElement('input', {
          id: 'cfg-max_monologue_sentences',
          type: 'number',
          min: 1,
          value: Number(config.max_monologue_sentences),
          onChange: function (e) {
            updateField('max_monologue_sentences', Number(e.target.value) || 1)
          },
          disabled: disabled,
          'data-testid': 'cfg-max_monologue_sentences',
          style: numberInputStyle,
        }),

        React.createElement(
          'label',
          { style: labelStyle, htmlFor: 'cfg-cooldown_sentences' },
          '冷却句数 (cooldown_sentences)',
        ),
        React.createElement('input', {
          id: 'cfg-cooldown_sentences',
          type: 'number',
          min: 0,
          value: Number(config.cooldown_sentences),
          onChange: function (e) {
            updateField('cooldown_sentences', Number(e.target.value) || 0)
          },
          disabled: disabled,
          'data-testid': 'cfg-cooldown_sentences',
          style: numberInputStyle,
        }),
      ),
    ),
  )
}
