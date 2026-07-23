import { describe, it, expect } from 'vitest'

import { transcriptToEditText, parseEditedText } from './transcriptEditorUtils'

describe('transcriptToEditText', function () {
  it('renders one [speaker] line per segment across messages', function () {
    var transcript = {
      messages: [
        {
          speaker: 'host',
          segments: [
            { text: '你好。' },
            { text: '我是主持人。' },
          ],
        },
        {
          speaker: 'guest',
          segments: [{ text: '很高兴来。' }],
        },
      ],
    }
    expect(transcriptToEditText(transcript)).toBe(
      '[host] 你好。\n[host] 我是主持人。\n[guest] 很高兴来。',
    )
  })

  it('falls back to message.content when a message has no segments', function () {
    var transcript = { messages: [{ speaker: 'host', content: '只有正文。' }] }
    expect(transcriptToEditText(transcript)).toBe('[host] 只有正文。')
  })

  it('accepts string segments and alt field names (speaker/agent/role, text/content)', function () {
    var transcript = {
      messages: [{ agent: 'a', segments: ['句一。'] }],
    }
    expect(transcriptToEditText(transcript)).toBe('[a] 句一。')
  })

  it('returns empty string for non-transcript input', function () {
    expect(transcriptToEditText(null)).toBe('')
    expect(transcriptToEditText({})).toBe('')
    expect(transcriptToEditText({ messages: 'nope' })).toBe('')
  })
})

describe('parseEditedText', function () {
  it('turns each [speaker] line into one message with one segment', function () {
    var out = parseEditedText('[host] 你好。\n[guest] 回应。')
    expect(out.messages).toEqual([
      { speaker: 'host', segments: [{ text: '你好。' }] },
      { speaker: 'guest', segments: [{ text: '回应。' }] },
    ])
  })

  it('skips blank lines (leading/trailing/middle, incl. \\r\\n)', function () {
    var out = parseEditedText('\r\n[host] a\r\n\r\n[guest] b\r\n')
    expect(out.messages.length).toBe(2)
  })

  it('treats an unprefixed line as a continuation of the previous segment', function () {
    var out = parseEditedText('[host] 第一句\n续行内容')
    expect(out.messages[0].segments[0].text).toBe('第一句 续行内容')
  })

  it('drops a leading unprefixed line (no attributable speaker)', function () {
    var out = parseEditedText('游离行\n[host] 正式句')
    expect(out.messages.length).toBe(1)
    expect(out.messages[0].speaker).toBe('host')
  })

  it('trims whitespace inside the speaker brackets', function () {
    var out = parseEditedText('[ host ] 内容')
    expect(out.messages[0].speaker).toBe('host')
  })

  it('keeps brackets that appear in the text after the first ]', function () {
    var out = parseEditedText('[host] a[b]c')
    expect(out.messages[0].speaker).toBe('host')
    expect(out.messages[0].segments[0].text).toBe('a[b]c')
  })

  it('produces empty messages for empty / all-blank input', function () {
    expect(parseEditedText('')).toEqual({ messages: [] })
    expect(parseEditedText('   \n\n  ')).toEqual({ messages: [] })
  })

  it('keeps two consecutive same-speaker lines as two separate messages', function () {
    var out = parseEditedText('[guest] 超级\n[guest] 模式识别机。')
    expect(out.messages.length).toBe(2)
    expect(out.messages[0].speaker).toBe('guest')
    expect(out.messages[1].speaker).toBe('guest')
  })
})

describe('round-trip', function () {
  it('parseEditedText(transcriptToEditText(t)) recovers the lines', function () {
    var transcript = {
      messages: [
        { speaker: 'host', segments: [{ text: '句一。' }, { text: '句二。' }] },
        { speaker: 'guest', segments: [{ text: '回应。' }] },
      ],
    }
    var text = transcriptToEditText(transcript)
    var parsed = parseEditedText(text)
    expect(parsed.messages).toEqual([
      { speaker: 'host', segments: [{ text: '句一。' }] },
      { speaker: 'host', segments: [{ text: '句二。' }] },
      { speaker: 'guest', segments: [{ text: '回应。' }] },
    ])
  })
})
