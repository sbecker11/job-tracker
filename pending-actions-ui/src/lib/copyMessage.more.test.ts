import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { copyMessageText, sameMessage, textFromCopyTarget } from './copyMessage'

beforeEach(() => {
  document.execCommand = () => true
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('copyMessageText with no field holding the message', () => {
  it('copies from a temporary field, then takes it off the page', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let selected = ''
    vi.spyOn(document, 'execCommand').mockImplementation(() => {
      const field = document.activeElement as HTMLTextAreaElement
      selected = field.value.slice(field.selectionStart, field.selectionEnd)
      return true
    })
    expect(copyMessageText('Hello recruiter')).toBe(true)
    expect(selected).toBe('Hello recruiter')
    const temp = document.querySelector('textarea')!
    expect(temp.getAttribute('aria-hidden')).toBe('true')
    vi.advanceTimersByTime(0)
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('reports no copy when the browser throws on the copy command', () => {
    vi.spyOn(document, 'execCommand').mockImplementation(() => {
      throw new Error('copy is not allowed here')
    })
    expect(copyMessageText('Hello recruiter')).toBe(false)
  })
})

describe('textFromCopyTarget', () => {
  it('is empty for a field with only a caret in it', () => {
    const area = document.createElement('textarea')
    area.value = 'Hello recruiter'
    area.setSelectionRange(4, 4)
    expect(textFromCopyTarget(area)).toBe('')
  })

  it('reads the selected part of a one-line field', () => {
    const input = document.createElement('input')
    input.value = 'RE: Globex ML Engineer'
    input.setSelectionRange(4, 10)
    expect(textFromCopyTarget(input)).toBe('Globex')
  })

  it('reads the page selection when the copy is not from a field', () => {
    const selection = vi.spyOn(document, 'getSelection')
    selection.mockReturnValue({ toString: () => 'Hello recruiter' } as Selection)
    expect(textFromCopyTarget(document.body)).toBe('Hello recruiter')
    selection.mockReturnValue(null)
    expect(textFromCopyTarget(null)).toBe('')
  })
})

describe('sameMessage', () => {
  it('ignores Windows line endings and outer blank space, and never matches nothing', () => {
    expect(sameMessage('Hi Sam,\r\n\r\nThanks.', 'Hi Sam,\n\nThanks.\n')).toBe(true)
    expect(sameMessage('', '')).toBe(false)
    expect(sameMessage('  ', '  ')).toBe(false)
  })
})
