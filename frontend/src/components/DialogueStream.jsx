import React from 'react'

/**
 * DialogueStream renders the live stream of dialogue events produced by the
 * backend WebSocket (plan §4.3).
 *
 * Render rules (plan §5 P1.7):
 *   - Each `sentence` event is its own div, colored per speaker.
 *   - agent_a and agent_b use distinct colors.
 *   - An `interruption` event renders as a horizontal divider labeled with
 *     "[<by> 打断]" plus the reason. `turn_ended.interrupted=true` is treated
 *     as a secondary signal — if no explicit `interruption` was emitted, we
 *     synthesize a divider so the user always sees the boundary.
 *
 * The component is pure: it derives the display model entirely from `events`.
 */

var SPEAKER_COLORS = {
  agent_a: '#1f6feb', // blue
  agent_b: '#cf222e', // red
}

var SPEAKER_LABELS = {
  agent_a: 'A',
  agent_b: 'B',
}

// Palette + stateless hash for speaker ids outside the agent_a/agent_b map
// (e.g. saved transcripts use role ids like "host"/"guest"). Keeps the live
// agent colors untouched while giving replayed transcripts distinct hues.
var FALLBACK_PALETTE = ['#0969da', '#1f883d', '#8250df', '#bf3989', '#bc4c00']
function fallbackSpeakerColor(speaker) {
  var hash = 0
  for (var i = 0; i < speaker.length; i++) {
    hash = (hash * 31 + speaker.charCodeAt(i)) | 0
  }
  return FALLBACK_PALETTE[Math.abs(hash) % FALLBACK_PALETTE.length]
}

/**
 * Build a list of renderable items from the raw event stream.
 * Each item is one of:
 *   { kind: 'sentence', key, speaker, segment_order, text }
 *   { kind: 'interruption', key, by, target, reason, synthesized }
 */
export function buildRenderItems(events) {
  var items = []
  if (!Array.isArray(events)) return items
  for (var i = 0; i < events.length; i++) {
    var ev = events[i]
    if (!ev || typeof ev !== 'object') continue
    if (ev.type === 'sentence') {
      items.push({
        kind: 'sentence',
        key: 'ev-' + i,
        speaker: ev.speaker,
        segment_order: ev.segment_order,
        text: ev.text,
      })
    } else if (ev.type === 'interruption') {
      items.push({
        kind: 'interruption',
        key: 'ev-' + i,
        by: ev.by,
        target: ev.target,
        reason: ev.reason,
        synthesized: false,
      })
    } else if (ev.type === 'turn_ended' && ev.interrupted) {
      // Secondary signal: a turn ended via interruption but no explicit
      // interruption event was emitted just before. Synthesize a divider so
      // the boundary is always visible. Skip if the previous item already
      // captures this interruption.
      var prev = items[items.length - 1]
      if (!prev || prev.kind !== 'interruption') {
        items.push({
          kind: 'interruption',
          key: 'ev-' + i + '-synth',
          by: null,
          target: ev.speaker,
          reason: 'turn interrupted',
          synthesized: true,
        })
      }
    }
  }
  return items
}

export default function DialogueStream(props) {
  var events = props.events || []
  var items = buildRenderItems(events)

  if (items.length === 0) {
    return React.createElement(
      'div',
      {
        'data-testid': 'dialogue-stream',
        style: { color: '#888', fontStyle: 'italic', padding: '1rem 0' },
      },
      '等待对话开始...',
    )
  }

  return React.createElement(
    'div',
    { 'data-testid': 'dialogue-stream', style: { lineHeight: 1.6 } },
    items.map(function (item) {
      if (item.kind === 'sentence') {
        var color = SPEAKER_COLORS[item.speaker] || fallbackSpeakerColor(item.speaker || '')
        var label = SPEAKER_LABELS[item.speaker] || item.speaker
        return React.createElement(
          'div',
          {
            key: item.key,
            'data-kind': 'sentence',
            'data-speaker': item.speaker,
            style: { color: color, margin: '4px 0' },
          },
          React.createElement('strong', null, '[' + label + '] '),
          item.text,
        )
      }
      // interruption divider
      var byLabel = item.by ? '[' + (SPEAKER_LABELS[item.by] || item.by) + ' 打断]' : '[打断]'
      return React.createElement(
        'div',
        {
          key: item.key,
          'data-kind': 'interruption',
          'data-by': item.by || '',
          'data-target': item.target || '',
          style: {
            borderTop: '1px dashed #999',
            marginTop: '12px',
            paddingTop: '4px',
            color: '#666',
            fontStyle: 'italic',
            fontSize: '0.9em',
          },
        },
        '── ',
        byLabel,
        item.reason ? ' ' + item.reason : '',
      )
    }),
  )
}
