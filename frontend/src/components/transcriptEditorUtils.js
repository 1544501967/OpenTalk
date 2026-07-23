/**
 * transcriptEditorUtils — pure helpers for the transcript text editor.
 *
 * The editor presents the transcript as a flat textarea where each segment
 * is one ``[speaker] text`` line (so the user can see the streaming-split
 * fragments and merge them by deleting the line break). These helpers
 * convert between the backend transcript shape and that flat text, and back.
 *
 * Style note: ``var`` + no JSX/const/let (node v16 / vite 4 compat), matching
 * the rest of frontend/src. Plain .js (no React) so it unit-tests in isolation.
 */

/**
 * Render a transcript dict as editable text: one ``[speaker] text`` line per
 * segment. Tolerates the same field-name variance as HistoryPanel's
 * transcriptToEvents (speaker/agent/role, text/content/message, segments as
 * objects or strings, messages possibly under ``events``).
 *
 * @param {Object} transcript
 * @returns {string}
 */
export function transcriptToEditText(transcript) {
  if (!transcript || typeof transcript !== 'object') return ''
  var messages = transcript.messages || transcript.events
  if (!Array.isArray(messages)) return ''
  var lines = []
  for (var i = 0; i < messages.length; i++) {
    var m = messages[i]
    if (!m) continue
    var speaker = m.speaker || m.agent || m.role || 'agent'
    var segs = Array.isArray(m.segments) ? m.segments : []
    if (segs.length === 0) {
      // Message with no segments → emit its flat text (if any) as one line.
      var flat = m.text || m.content || m.message || ''
      if (flat) lines.push('[' + speaker + '] ' + flat)
      continue
    }
    for (var j = 0; j < segs.length; j++) {
      var seg = segs[j]
      var segText = typeof seg === 'string' ? seg : (seg && (seg.text || seg.content)) || ''
      lines.push('[' + speaker + '] ' + segText)
    }
  }
  return lines.join('\n')
}

/**
 * Parse edited textarea text back into ``{messages: [{speaker, segments:
 * [{text}]}]}`` for the PUT /api/sessions/{id}/transcript body.
 *
 * Rules:
 *   * ``[speaker] text`` → a new message with one segment (one 朗读单元).
 *   * A line without a ``[speaker]`` prefix is a continuation: appended to
 *     the previous segment's text (tolerates soft line-wraps from pasting).
 *   * A leading line with no prefix (no prior message) is dropped — it has no
 *     attributable speaker.
 *   * Blank lines (incl. ``\r\n``) are skipped.
 *
 * @param {string} text
 * @returns {{messages: Array<{speaker: string, segments: Array<{text: string}>}>}}
 */
export function parseEditedText(text) {
  var messages = []
  if (typeof text !== 'string') return { messages: messages }
  var lines = text.split(/\r?\n/)
  var cur = null
  for (var i = 0; i < lines.length; i++) {
    var s = lines[i].trim()
    if (s === '') continue
    var m = /^\[([^\]]+)\]\s*(.*)$/.exec(s)
    if (m) {
      cur = { speaker: m[1].trim(), segments: [{ text: m[2] }] }
      messages.push(cur)
    } else if (cur) {
      var segs = cur.segments
      segs[segs.length - 1].text += ' ' + s
    }
    // else: leading unprefixed line — drop (cannot attribute a speaker).
  }
  return { messages: messages }
}
