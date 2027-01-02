import { act, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { openLocalUrl, sendRoutes, type ReplyPlan, type SendRoute } from '../lib/links'
import type { QualityContext } from '../lib/replyQuality'
import {
  button,
  cleanup,
  click,
  findButton,
  flush,
  jsonResponse,
  mount,
  OFFICE_URL,
  pressKey,
  SERVER_URL,
  setPageUrl,
  type,
} from '../testing/dom'
import { replyPlan, THREAD_URL } from '../testing/fixtures'
import { MessageActions, type MessageActionsProps } from './MessageActions'

vi.mock('../lib/links', async (orig) => ({
  ...(await orig<typeof import('../lib/links')>()),
  openLocalUrl: vi.fn(),
}))

const SIG = 'Best, Shawn\nshawn.becker@spexture.com'
const CLEAN = `Hi Sam,\n\nHappy to talk this week.\n\n${SIG}`
const QUALITY: QualityContext = { firstName: 'Sam', theirMessage: '', kind: 'reply' }
const LOG_HREF = 'leadstatus://set?key=globex%3A%3Aml%20engineer&status=new&sent_channel=email&sent_message=Hi%20Sam'
const PHONE = '801-555-0142'

function routeFor(plan: Partial<ReplyPlan> = {}): SendRoute {
  return sendRoutes({ plan: replyPlan(plan), sender: { name: 'Sam Example', company: 'Globex', title: 'ML Engineer' } })[0]
}
const EMAIL = routeFor()
const THREAD = routeFor({ routes: [{ kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true }] })
const PROFILE = routeFor({
  routes: [{ kind: 'profile', channel: 'linkedin', to: 'https://www.linkedin.com/in/sam-example-0142' }],
})
const TEXT = routeFor({ routes: [{ kind: 'text', channel: 'other', to: PHONE }] })

type Props = Partial<MessageActionsProps> & { initial?: string; fixable?: boolean }

/** The message field with the button row under it, as every card lays them out. */
function Composer({ initial = CLEAN, fixable = true, ...rest }: Props) {
  const [text, setText] = useState(initial)
  return (
    <div className="followup-preview">
      <textarea className="draft" value={text} onChange={(e) => setText(e.target.value)} />
      <MessageActions text={text} onTextChange={fixable ? setText : undefined} quality={QUALITY} {...rest} />
    </div>
  )
}

async function compose(props: Props = {}): Promise<HTMLDivElement> {
  return (await mount(<Composer {...props} />)).host
}

function area(host: Element): HTMLTextAreaElement {
  return host.querySelector<HTMLTextAreaElement>('textarea.draft')!
}

function reviewTitle(host: Element): string | undefined {
  return host.querySelector('.quality-title')?.textContent ?? undefined
}

function applyFixButtons(host: Element): HTMLButtonElement[] {
  return [...host.querySelectorAll<HTMLButtonElement>('.quality-item button')]
}

/** The line shown when the browser copy command did not work. */
function manualCopyHint(host: Element): Element | undefined {
  return [...host.querySelectorAll('p.quality-review')].find((p) => p.textContent?.includes('The reply is selected.'))
}

/** What the browser does when the user copies with the whole message selected. */
async function userCopies(field: HTMLTextAreaElement, from = 0, to = field.value.length): Promise<void> {
  field.focus()
  field.setSelectionRange(from, to)
  await act(async () => {
    field.dispatchEvent(new Event('copy', { bubbles: true }))
  })
  await flush()
}

const stayOnPage = (e: Event) => {
  if (e.target instanceof Element && e.target.closest('a')) e.preventDefault()
}

const execCommand = vi.fn((_command: string) => true)
const fixedNow = new Date(2026, 10, 5, 9, 41)
const clock = fixedNow.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

beforeEach(() => {
  setPageUrl(OFFICE_URL)
  execCommand.mockImplementation(() => true)
  document.execCommand = execCommand
  document.addEventListener('click', stayOnPage)
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(fixedNow)
})

afterEach(() => {
  cleanup()
  document.removeEventListener('click', stayOnPage)
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('MessageActions: Copy message', () => {
  it('copies a clean message and says so', async () => {
    const onSendOpened = vi.fn()
    const host = await compose({ route: EMAIL, onSendOpened })
    const copy = button(host, 'Copy message')
    expect(copy.className).toBe('btn primary')
    // Send message is on from the start: it checks and copies by itself.
    expect(button(host, 'Send message').tagName).toBe('BUTTON')

    await click(copy)
    expect(execCommand).toHaveBeenCalledTimes(1)
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(area(host).selectionStart).toBe(0)
    expect(area(host).selectionEnd).toBe(CLEAN.length)
    expect(button(host, 'Copied ✓').className).toBe('btn')
    expect(host.querySelector('.quality-ok')?.textContent).toBe('Quality check passed ✓ — copied.')
    expect(reviewTitle(host)).toBeUndefined()

    // Every email goes from the Spexture mailbox through the page, never a Gmail window.
    const send = button(host, 'Send message')
    expect(send.tagName).toBe('BUTTON')
    expect(send.title).toBe(EMAIL.step)
    expect(host.querySelector('a[href*="mail.google.com"]')).toBeNull()
    await click(send)
    expect(host.querySelector('.send-confirm')).not.toBeNull()
  })

  it('an edit after the copy means the new text is checked and copied again', async () => {
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(execCommand).toHaveBeenCalledTimes(1)
    await type(area(host), `${CLEAN}\nP.S. Tuesday works.`)
    expect(button(host, 'Copy message')).toBeTruthy()
    expect(host.querySelector('.quality-ok')).toBeNull()
    await click(button(host, 'Send message'))
    expect(execCommand).toHaveBeenCalledTimes(2)
    expect(button(host, 'Copied ✓')).toBeTruthy()
  })

  it('a click with no mouse press before it (keyboard) copies too, once', async () => {
    const host = await compose({ route: EMAIL })
    await act(async () => {
      button(host, 'Copy message').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    await flush()
    expect(execCommand).toHaveBeenCalledTimes(1)
    expect(button(host, 'Copied ✓')).toBeTruthy()
  })

  it('is off for an empty message', async () => {
    const host = await compose({ initial: '  \n', route: EMAIL })
    expect((button(host, 'Copy message') as HTMLButtonElement).disabled).toBe(true)
    expect(button(host, 'Send message').className).toContain('disabled')
  })

  it('holds the copy back and lists what to change when the quality check finds something', async () => {
    const host = await compose({ initial: `Hi Sam,\n\nI would need $90/hr for this.\n\n${SIG}`, route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(execCommand).not.toHaveBeenCalled()
    expect(reviewTitle(host)).toBe('Quality check — 1 suggestion before you copy')
    const item = host.querySelector('.quality-item')!
    expect(item.className).toBe('quality-item rule')
    expect(item.querySelector('.quality-level')?.textContent).toBe('House rule')
    expect(item.textContent).toContain('States a rate or dollar figure.')
    expect(item.querySelector('.quality-suggestion')?.textContent).toContain('never state a figure')
    expect(applyFixButtons(host)).toHaveLength(0)
    expect(button(host, 'Copy message')).toBeTruthy()
    // Send message runs the same check: nothing is copied and nothing opens.
    await click(button(host, 'Send message'))
    expect(execCommand).not.toHaveBeenCalled()
    expect(host.querySelector('.send-confirm')).toBeNull()
  })

  it('"Apply fix" rewrites the message and checks it again, one suggestion at a time', async () => {
    const host = await compose({ initial: 'Hi Pat,\n\nThanks for the details.', route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(reviewTitle(host)).toBe('Quality check — 2 suggestions before you copy')
    expect([...host.querySelectorAll('.quality-level')].map((l) => l.textContent)).toEqual(['Suggestion', 'Suggestion'])
    expect(host.querySelector('.quality-item')?.textContent).toContain('Greets "Pat", but you\'re writing to Sam.')

    await click(applyFixButtons(host)[0])
    expect(area(host).value).toBe('Hi Sam,\n\nThanks for the details.')
    expect(reviewTitle(host)).toBe('Quality check — 1 suggestion before you copy')

    await click(applyFixButtons(host)[0])
    expect(area(host).value).toBe(`Hi Sam,\n\nThanks for the details.\n\n${SIG}`)
    expect(reviewTitle(host)).toBeUndefined()
    // Fixing is not copying: the copy is still to do.
    expect(execCommand).not.toHaveBeenCalled()
    expect(host.querySelector('.quality-ok')).toBeNull()
    await click(button(host, 'Copy message'))
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(host.querySelector('.quality-ok')?.textContent).toBe('Quality check passed ✓ — copied.')
  })

  it('shows the suggestions without "Apply fix" where the text cannot be written back', async () => {
    const host = await compose({ initial: 'Hi Pat,\n\nThanks for the details.', fixable: false })
    await click(button(host, 'Copy message'))
    expect(host.querySelectorAll('.quality-item')).toHaveLength(2)
    expect(applyFixButtons(host)).toHaveLength(0)
  })

  it('"Copy anyway" copies the message as it stands', async () => {
    const text = 'Hi Pat,\n\nThanks for the details.'
    const host = await compose({ initial: text, route: EMAIL })
    await click(button(host, 'Copy message'))
    await click(button(host, 'Copy anyway'))
    expect(execCommand).toHaveBeenCalledTimes(1)
    expect(area(host).selectionEnd).toBe(text.length)
    expect(button(host, 'Copied anyway ✓').className).toBe('btn muted')
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(button(host, 'Send message').tagName).toBe('BUTTON')
    // The suggestions stay up, so this is not reported as a passed check.
    expect(reviewTitle(host)).toBe('Quality check — 2 suggestions before you copy')
    expect(host.querySelector('.quality-ok')).toBeNull()
  })

  it('"Copy anyway" and "Check again & copy" answer a keyboard click as well', async () => {
    const host = await compose({ initial: 'Hi Pat,\n\nThanks for the details.' })
    await click(button(host, 'Copy message'))
    await act(async () => {
      button(host, 'Check again & copy').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    await flush()
    expect(execCommand).not.toHaveBeenCalled()
    expect(reviewTitle(host)).toBe('Quality check — 2 suggestions before you copy')
    await act(async () => {
      button(host, 'Copy anyway').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    await flush()
    expect(execCommand).toHaveBeenCalledTimes(1)
    expect(button(host, 'Copied anyway ✓')).toBeTruthy()
  })

  it('"Check again & copy" copies once the message has been fixed by hand', async () => {
    const host = await compose({ initial: 'Hi Pat,\n\nThanks for the details.' })
    await click(button(host, 'Copy message'))
    await type(area(host), CLEAN)
    expect(reviewTitle(host)).toBe('Quality check — 2 suggestions before you copy')
    await click(button(host, 'Check again & copy'))
    expect(reviewTitle(host)).toBeUndefined()
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(host.querySelector('.quality-ok')?.textContent).toBe('Quality check passed ✓ — copied.')
  })
})

describe('MessageActions: Send message on a LinkedIn thread', () => {
  it('checks and copies the message, then opens the thread, in one click', async () => {
    const onSendOpened = vi.fn()
    const host = await compose({ route: THREAD, onSendOpened })
    const send = button(host, 'Send message') as HTMLAnchorElement
    expect(send.tagName).toBe('A')
    expect(send.getAttribute('href')).toBe(THREAD_URL)
    await click(send)
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(onSendOpened).toHaveBeenCalledTimes(1)
  })

  it('opens nothing while the quality check has a suggestion', async () => {
    const onSendOpened = vi.fn()
    const host = await compose({ initial: `Hi Sam,\n\nI would need $90/hr.\n\n${SIG}`, route: THREAD, onSendOpened })
    const send = button(host, 'Send message')
    await click(send)
    expect(onSendOpened).not.toHaveBeenCalled()
    expect(reviewTitle(host)).toBe('Quality check — 1 suggestion before you copy')
  })

  it('is off with no message', async () => {
    const host = await compose({ initial: '', route: THREAD })
    expect(button(host, 'Send message').tagName).toBe('SPAN')
  })
})

describe('MessageActions: when the browser will not copy for the page', () => {
  beforeEach(() => {
    execCommand.mockImplementation(() => false)
  })

  it('asks for a manual copy and keeps Send message off', async () => {
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(manualCopyHint(host)?.textContent).toContain('Right-click Copy, or press Command+C or Control+C.')
    expect(manualCopyHint(host)?.getAttribute('role')).toBe('status')
    expect(button(host, 'Copy message')).toBeTruthy()
    // Send message cannot go ahead without the copy either.
    await click(button(host, 'Send message'))
    expect(host.querySelector('.send-confirm')).toBeNull()
    expect(host.querySelector('.quality-ok')).toBeNull()
  })

  it('notices the manual copy of the whole message and turns Send message on', async () => {
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    await userCopies(area(host))
    expect(manualCopyHint(host)).toBeUndefined()
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(button(host, 'Send message').tagName).toBe('BUTTON')
  })

  it('does not count a copy of part of the message, or of other text on the page', async () => {
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    await userCopies(area(host), 0, 7)
    expect(button(host, 'Copy message')).toBeTruthy()
    area(host).setSelectionRange(0, 0)
    area(host).blur()
    vi.spyOn(document, 'getSelection').mockReturnValue({ toString: () => 'Globex — ML Engineer' } as Selection)
    await act(async () => {
      document.body.dispatchEvent(new Event('copy', { bubbles: true }))
    })
    await flush()
    expect(button(host, 'Copy message')).toBeTruthy()
    expect(manualCopyHint(host)).toBeTruthy()
  })

  it('counts the message selected as page text (not in the field) and copied', async () => {
    const host = await compose({ route: EMAIL })
    const selection = vi.spyOn(document, 'getSelection').mockReturnValue({ toString: () => `${CLEAN}\r\n` } as Selection)
    await act(async () => {
      host.dispatchEvent(new Event('copy', { bubbles: true }))
    })
    await flush()
    selection.mockRestore()
    expect(button(host, 'Copied ✓')).toBeTruthy()
  })

  it('counts a copy event raised during the copy command even when the command reports failure', async () => {
    execCommand.mockImplementation(() => {
      document.activeElement?.dispatchEvent(new Event('copy', { bubbles: true }))
      return false
    })
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(manualCopyHint(host)).toBeUndefined()
    expect(button(host, 'Send message').tagName).toBe('BUTTON')
  })
})

describe('MessageActions: Control+C in the message field', () => {
  it('runs the copy and counts it when the whole message is selected', async () => {
    const host = await compose({ route: EMAIL })
    area(host).focus()
    area(host).setSelectionRange(0, CLEAN.length)
    await pressKey(area(host), 'c', { ctrlKey: true })
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(button(host, 'Copied ✓')).toBeTruthy()
    expect(button(host, 'Send message').tagName).toBe('BUTTON')
  })

  it('leaves other keys, other modifiers and partial selections alone', async () => {
    const host = await compose({ route: EMAIL })
    area(host).focus()
    area(host).setSelectionRange(0, CLEAN.length)
    await pressKey(area(host), 'v', { ctrlKey: true })
    await pressKey(area(host), 'c')
    await pressKey(area(host), 'c', { ctrlKey: true, shiftKey: true })
    await pressKey(area(host), 'c', { ctrlKey: true, altKey: true })
    await pressKey(area(host), 'c', { ctrlKey: true, metaKey: true })
    area(host).setSelectionRange(0, 5)
    await pressKey(area(host), 'C', { ctrlKey: true })
    expect(execCommand).not.toHaveBeenCalled()
    expect(button(host, 'Copy message')).toBeTruthy()
  })

  it('does not claim a copy when the browser refuses or throws', async () => {
    const host = await compose({ route: EMAIL })
    area(host).focus()
    area(host).setSelectionRange(0, CLEAN.length)
    execCommand.mockImplementation(() => false)
    await pressKey(area(host), 'c', { ctrlKey: true })
    execCommand.mockImplementation(() => {
      throw new Error('copy is not allowed here')
    })
    await pressKey(area(host), 'c', { ctrlKey: true })
    expect(execCommand).toHaveBeenCalledTimes(2)
    expect(button(host, 'Copy message')).toBeTruthy()
  })
})

describe('MessageActions: Send message', () => {
  it('stays off and says why when there is no way to reach them', async () => {
    const host = await compose()
    await click(button(host, 'Copy message'))
    const send = button(host, 'Send message')
    expect(send.tagName).toBe('SPAN')
    expect(send.title).toBe('No email, LinkedIn or phone found')
    expect(host.querySelector('.send-how')).toBeNull()
  })

  it('does not say nothing was found when there is a text route but nothing to open yet', async () => {
    // Manage Lead builds the SendText link from the message, so an empty box has none.
    const empty = await compose({ route: TEXT, selfLogHref: '', initial: '' })
    const off = button(empty, 'Send message')
    expect(off.tagName).toBe('SPAN')
    expect(off.title).toBe('Write the message first')
    cleanup()
    const noLink = await compose({ route: TEXT })
    await click(button(noLink, 'Copy message'))
    expect(button(noLink, 'Send message').title).toBe('No send link for text here; send it yourself, then click Message sent?')
  })

  it('says next to the buttons what the route opens', async () => {
    const mail = await compose({ route: EMAIL })
    expect(mail.querySelector('.send-how')?.textContent).toBe('sends from shawn.becker@spexture.com')
    cleanup()
    const thread = await compose({ route: THREAD })
    expect(thread.querySelector('.send-how')?.textContent).toBe('Paste into the thread.')
    cleanup()
    const profile = await compose({ route: PROFILE })
    expect(profile.querySelector('.send-how')?.textContent).toBe('opens LinkedIn profile')
  })

  it('on a route that sends and logs by itself, opens the helper link and counts the message as sent', async () => {
    const onMessageSent = vi.fn()
    const onSendOpened = vi.fn()
    const selfLogHref = 'sendtext://send?key=globex&to=801-555-0142&message=Hi%20Sam'
    const host = await compose({ route: TEXT, selfLogHref, messageSentHref: LOG_HREF, onMessageSent, onSendOpened })
    vi.stubGlobal('fetch', vi.fn())
    await click(button(host, 'Copy message'))
    const send = button(host, 'Send message')
    expect(send.getAttribute('href')).toBe(selfLogHref)
    expect(send.getAttribute('target')).toBeNull()
    await click(send)
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect(onSendOpened).not.toHaveBeenCalled()
    // The helper logs it; the page does not post it a second time.
    expect(fetch).not.toHaveBeenCalled()
    const sent = button(host, 'Message sent ✓') as HTMLButtonElement
    expect(sent.disabled).toBe(true)
    expect(host.querySelector('.send-status')?.textContent).toBe(`Message sent ✓ — logged at ${clock}.`)
  })

  it('stays off on such a route until there is a helper link to open', async () => {
    const host = await compose({ route: TEXT })
    await click(button(host, 'Copy message'))
    expect(button(host, 'Send message').tagName).toBe('SPAN')
  })
})

describe('MessageActions: sending an email from the page', () => {
  const SENT = { ok: true, from: 'shawn.becker@spexture.com', to: 'sam@globex.example', attached: [], filed: true, logged: true }
  const FOLDER = '/Users/someone/Desktop/Resumes/2026/Globex'

  function sendCalls(fetchMock: ReturnType<typeof vi.fn>) {
    return fetchMock.mock.calls.filter(([url]) => url === '/api/send-email').map(([, init]) => JSON.parse(init.body))
  }

  async function ready(props: Props = {}): Promise<HTMLDivElement> {
    const host = await compose({ route: EMAIL, messageSentHref: LOG_HREF, ...props })
    await click(button(host, 'Copy message'))
    return host
  }

  it('says it sends from the Spexture address, and asks before sending', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const host = await compose({ route: EMAIL, messageSentHref: LOG_HREF })
    expect(host.querySelector('.send-how')?.textContent).toBe('sends from shawn.becker@spexture.com')

    // No Copy message first: Send message checks and copies it itself.
    const send = button(host, 'Send message')
    expect(send.tagName).toBe('BUTTON')
    await click(send)

    expect(host.querySelector('.send-confirm p')?.textContent).toBe(
      'Send this message to sam@globex.example from shawn.becker@spexture.com? Subject: RE: Globex ML Engineer',
    )
    expect(host.querySelector('.send-attach')).toBeNull()
    expect(sendCalls(fetchMock)).toEqual([])
  })

  it('Cancel closes the question and sends nothing', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const host = await ready()
    await click(button(host, 'Send message'))
    await click(button(host, 'Cancel'))

    expect(host.querySelector('.send-confirm')).toBeNull()
    expect(sendCalls(fetchMock)).toEqual([])
  })

  it('Send now sends the message with its log fields, then counts it as sent', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const onMessageSent = vi.fn()
    const host = await ready({ onMessageSent })
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    expect(sendCalls(fetchMock)).toEqual([
      {
        to: 'sam@globex.example',
        subject: 'RE: Globex ML Engineer',
        body: CLEAN,
        log: { scheme: 'leadstatus', key: 'globex::ml engineer', status: 'new', sent_channel: 'email', sent_message: 'Hi Sam' },
      },
    ])
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect(host.querySelector('.send-confirm')).toBeNull()
    expect(host.textContent).toContain('Sent to sam@globex.example from shawn.becker@spexture.com.')
    expect((button(host, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
    const off = button(host, 'Send message')
    expect(off.tagName).toBe('SPAN')
    expect(off.title).toBe('Already sent')
  })

  it('offers the résumé and cover letter, ticked when the message mentions an attachment', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ...SENT, attached: ['Resume.docx', 'Cover_Letter.docx'] }))
    vi.stubGlobal('fetch', fetchMock)
    const host = await ready({ initial: `Hi Sam,\n\nMy résumé is attached.\n\n${SIG}`, packageFolder: FOLDER })
    await click(button(host, 'Send message'))
    const box = host.querySelector<HTMLInputElement>('.send-attach input')!
    expect(box.checked).toBe(true)
    expect(host.querySelector('.send-confirm .quality-review')).toBeNull()

    await click(button(host, 'Send now'))
    await flush()

    expect(sendCalls(fetchMock)[0].attach_folder).toBe(FOLDER)
    expect(host.textContent).toContain(
      'Sent to sam@globex.example from shawn.becker@spexture.com with Resume.docx and Cover_Letter.docx.',
    )
  })

  it('warns when the message mentions an attachment and nothing will be attached', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(SENT)))
    const host = await ready({ initial: `Hi Sam,\n\nMy résumé is attached.\n\n${SIG}`, packageFolder: FOLDER })
    await click(button(host, 'Send message'))
    await click(host.querySelector<HTMLInputElement>('.send-attach input')!)

    expect(host.querySelector('.send-confirm .quality-review')?.textContent).toBe(
      'The message mentions an attachment, and nothing will be attached.',
    )
  })

  it('leaves the box unticked when the message does not mention one, and sends no folder', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const host = await ready({ packageFolder: FOLDER })
    await click(button(host, 'Send message'))
    expect(host.querySelector<HTMLInputElement>('.send-attach input')!.checked).toBe(false)
    await click(button(host, 'Send now'))
    await flush()

    expect(sendCalls(fetchMock)[0].attach_folder).toBeUndefined()
  })

  it('says why a message did not go, and lets it be sent again', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'The mail server did not accept the message: timed out' }, false, 400))
      .mockRejectedValueOnce('boom')
      .mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const onMessageSent = vi.fn()
    const host = await ready({ onMessageSent })
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    expect(host.querySelector('.send-confirm .quality-review')?.textContent).toBe(
      'The mail server did not accept the message: timed out',
    )
    expect(onMessageSent).not.toHaveBeenCalled()

    await click(button(host, 'Send now'))
    await flush()
    expect(host.querySelector('.send-confirm .quality-review')?.textContent).toBe(
      'No answer from mini1. Check the Spexture Sent folder before sending again.',
    )

    await click(button(host, 'Send now'))
    await flush()
    expect(onMessageSent).toHaveBeenCalledTimes(1)
  })

  it('says so when the message went but was not logged or filed', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse({ ...SENT, filed: false, logged: false, logError: 'Message sent needs a lead and a status.' })),
    )
    const host = await ready()
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    expect(host.querySelector('p.quality-review')?.textContent).toBe(
      'Sent to sam@globex.example from shawn.becker@spexture.com. It was not logged on the lead: Message sent needs a lead and a status. No copy was filed in the Sent folder. Click "Message sent?" to log it.',
    )
  })

  it('when the send was not logged, keeps the card and leaves Message sent? to log it by hand', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ...SENT, logged: false, logError: 'database is locked' }))
    vi.stubGlobal('fetch', fetchMock)
    const onMessageSent = vi.fn()
    const host = await ready({ onMessageSent })
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    // The lead is not marked done, and the mail cannot be sent a second time.
    expect(onMessageSent).not.toHaveBeenCalled()
    expect(button(host, 'Send message').title).toBe('Already sent')
    expect(host.querySelector('.send-confirm')).toBeNull()

    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    await click(button(host, 'Message sent?'))
    await flush()
    expect(fetchMock.mock.calls.at(-1)![0]).toBe('/api/message-sent')
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect(host.querySelector('p.quality-ok')?.textContent).toContain('Sent to sam@globex.example')
  })

  it('an edit after the confirm step opened closes it until the message is checked again', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(SENT))
    vi.stubGlobal('fetch', fetchMock)
    const host = await ready()
    await click(button(host, 'Send message'))
    expect(host.querySelector('.send-confirm')).not.toBeNull()

    await type(area(host), `${CLEAN} `)
    expect(host.querySelector('.send-confirm')).toBeNull()

    // Copying again does not reopen it: Send message must be pressed again.
    await click(button(host, 'Copy message'))
    expect(host.querySelector('.send-confirm')).toBeNull()
    expect(sendCalls(fetchMock)).toEqual([])
  })

  it('sends once when Send now is pressed twice before the first answer', async () => {
    let answer: (r: Response) => void = () => {}
    const fetchMock = vi.fn().mockReturnValue(new Promise<Response>((resolve) => (answer = resolve)))
    vi.stubGlobal('fetch', fetchMock)
    const host = await ready()
    await click(button(host, 'Send message'))
    const now = button(host, 'Send now')
    now.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    now.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    answer(jsonResponse(SENT))
    await flush()

    expect(sendCalls(fetchMock)).toHaveLength(1)
  })

  it('shows a warning about a message that did go', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ ...SENT, warning: 'The mail server refused the copy to x@example.test.' })))
    const host = await ready()
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    expect(host.textContent).toContain('The mail server refused the copy to x@example.test.')
  })

  it('reports a send that was not logged even with no reason given', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ ...SENT, logged: false })))
    const host = await ready()
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    await flush()

    expect(host.textContent).toContain('It was not logged on the lead.')
  })

  it('with nothing to log the send against, still sends from Spexture and says it was not logged', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ...SENT, logged: false }))
    vi.stubGlobal('fetch', fetchMock)
    const host = await compose({ route: EMAIL })
    await click(button(host, 'Copy message'))
    expect(button(host, 'Send message').tagName).toBe('BUTTON')
    expect(host.querySelector('.send-how')?.textContent).toBe('sends from shawn.becker@spexture.com')
    await click(button(host, 'Send message'))
    await click(button(host, 'Send now'))
    const [call] = sendCalls(fetchMock)
    expect(call.to).toBe('sam@globex.example')
    expect(call.log).toBeUndefined()
    expect(host.textContent).toContain('This message is not on a lead yet, so it was not logged.')
    expect(host.textContent).not.toContain('Click "Message sent?" to log it.')
  })
})

describe('MessageActions: Message sent?', () => {
  it('is off when nothing would record the click', async () => {
    const host = await compose({ route: EMAIL })
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
  })

  it('with no log link, hands the logging to the caller and shows the time', async () => {
    const onMessageSent = vi.fn()
    const host = await compose({ route: EMAIL, onMessageSent })
    const sent = button(host, 'Message sent?') as HTMLButtonElement
    expect(sent.disabled).toBe(false)
    expect(sent.title).toBe('After you send it: log the message and start the wait clock')
    await click(sent)
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    const done = button(host, 'Message sent ✓') as HTMLButtonElement
    expect(done.className).toBe('btn muted')
    expect(done.disabled).toBe(true)
    expect(host.querySelector('.send-status')?.textContent).toBe(`Message sent ✓ — logged at ${clock}.`)
  })

  it('shows "Logging…" while the caller is busy, and the tick when it was already logged', async () => {
    const onMessageSent = vi.fn()
    const busy = await compose({ onMessageSent, messageSentBusy: true })
    expect((button(busy, 'Logging…') as HTMLButtonElement).disabled).toBe(true)
    cleanup()
    const done = await compose({ onMessageSent, messageSentDone: true })
    expect((button(done, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
    expect(done.querySelector('.send-status')).toBeNull()
    cleanup()
    const doneWithLink = await compose({ onMessageSent, messageSentDone: true, messageSentHref: LOG_HREF })
    expect((button(doneWithLink, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
  })

  it('cannot be clicked again while the caller is still logging a message that has a log link', async () => {
    // The row was scrolled away and back while its reply is being recorded:
    // the button reads "Logging…" from the caller's flag alone.
    const request = vi.fn(async () => jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', request)
    const onMessageSent = vi.fn()
    const host = await compose({ messageSentHref: LOG_HREF, onMessageSent, messageSentBusy: true })
    const waiting = button(host, 'Logging…') as HTMLButtonElement
    expect(waiting.disabled).toBe(true)
    await click(waiting)
    await flush()
    expect(request).not.toHaveBeenCalled()
    expect(onMessageSent).not.toHaveBeenCalled()
  })

  it('posts a log link to the page server, waits, then marks the message sent', async () => {
    let answer: (res: Response) => void = () => {}
    const request = vi.fn(
      (_url: string, _init?: RequestInit) =>
        new Promise<Response>((resolve) => {
          answer = resolve
        }),
    )
    vi.stubGlobal('fetch', request)
    const onMessageSent = vi.fn()
    const host = await compose({ route: EMAIL, messageSentHref: LOG_HREF, onMessageSent })
    await click(button(host, 'Message sent?'))
    expect(request).toHaveBeenCalledTimes(1)
    const [url, init] = request.mock.calls[0]
    expect(url).toBe('/api/message-sent')
    expect(init?.method).toBe('POST')
    expect(JSON.parse(String(init?.body))).toEqual({
      scheme: 'leadstatus',
      key: 'globex::ml engineer',
      status: 'new',
      sent_channel: 'email',
      sent_message: 'Hi Sam',
    })
    const waiting = button(host, 'Logging…') as HTMLButtonElement
    expect(waiting.disabled).toBe(true)
    expect(onMessageSent).not.toHaveBeenCalled()

    await act(async () => {
      answer(jsonResponse({ ok: true }))
    })
    await flush()
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect((button(host, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
    expect(host.querySelector('.send-status')?.textContent).toBe(`Message sent ✓ — logged at ${clock}.`)
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('shows the server reason and stays clickable when the log is refused, then clears it on a retry that works', async () => {
    const request = vi
      .fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'No lead has that key.' }, false, 404))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', request)
    const onMessageSent = vi.fn()
    const host = await compose({ route: EMAIL, messageSentHref: LOG_HREF, onMessageSent })
    await click(button(host, 'Message sent?'))
    const error = [...host.querySelectorAll('p.quality-review')].map((p) => p.textContent?.trim())
    expect(error).toEqual(['No lead has that key.'])
    expect(onMessageSent).not.toHaveBeenCalled()
    expect(host.querySelector('.send-status')).toBeNull()
    const again = button(host, 'Message sent?') as HTMLButtonElement
    expect(again.disabled).toBe(false)

    await click(again)
    expect(request).toHaveBeenCalledTimes(2)
    expect(host.querySelector('p.quality-review')).toBeNull()
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect(button(host, 'Message sent ✓')).toBeTruthy()
  })

  it('says the server could not be reached when the request itself fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    const onMessageSent = vi.fn()
    const host = await compose({ messageSentHref: LOG_HREF, onMessageSent })
    await click(button(host, 'Message sent?'))
    expect(host.querySelector('p.quality-review')?.textContent).toBe('Could not reach mini1 to log the message.')
    expect(onMessageSent).not.toHaveBeenCalled()
    expect(findButton(host, 'Message sent ✓')).toBeUndefined()
  })

  it('does not post a link the server has no logger for; the caller alone hears of it', async () => {
    const request = vi.fn()
    vi.stubGlobal('fetch', request)
    const onMessageSent = vi.fn()
    const host = await compose({ messageSentHref: 'sentscan://run?key=globex', onMessageSent })
    await click(button(host, 'Message sent?'))
    expect(request).not.toHaveBeenCalled()
    expect(onMessageSent).toHaveBeenCalledTimes(1)
    expect(button(host, 'Message sent ✓')).toBeTruthy()
  })
})

describe('MessageActions: résumé package', () => {
  const FOLDER = 'Globex/ML Engineer'

  it('shows neither package button on a lead without a package', async () => {
    const host = await compose({ route: EMAIL })
    expect(findButton(host, 'Package sent?')).toBeUndefined()
    expect(findButton(host, 'Show résumé & cover letter')).toBeUndefined()
  })

  it('"Package sent?" marks the package through its helper link and shows the time beside the message time', async () => {
    const onPackageSent = vi.fn()
    const onMessageSent = vi.fn()
    const host = await compose({ packageSentHref: 'mps://mark?key=globex', onPackageSent, onMessageSent })
    const mark = button(host, 'Package sent?')
    expect(mark.getAttribute('href')).toBe('mps://mark?key=globex')
    expect(mark.className).toBe('btn')
    await click(mark)
    expect(onPackageSent).toHaveBeenCalledTimes(1)
    expect(button(host, 'Package sent ✓').className).toBe('btn muted')
    expect(host.querySelector('.send-status')?.textContent).toBe(`Package sent ✓ — marked at ${clock}.`)
    await click(button(host, 'Message sent?'))
    expect(host.querySelector('.send-status')?.textContent).toBe(
      `Message sent ✓ — logged at ${clock}. Package sent ✓ — marked at ${clock}.`,
    )
  })

  it('from another computer, opens the shared folder and does not ask the server', async () => {
    const request = vi.fn()
    vi.stubGlobal('fetch', request)
    const host = await compose({ packageFolder: FOLDER })
    await click(button(host, 'Show résumé & cover letter'))
    expect(request).not.toHaveBeenCalled()
    expect(openLocalUrl).toHaveBeenCalledTimes(1)
    expect(openLocalUrl).toHaveBeenCalledWith('smb://mini1.local/Resumes/2026/Globex/ML%20Engineer')
    expect(host.querySelector('.quality-ok')?.textContent).toBe('Opened the lead folder.')
  })

  it('says so when the folder is not one the page can open', async () => {
    const host = await compose({ packageFolder: '/Users/someone/Elsewhere' })
    await click(button(host, 'Show résumé & cover letter'))
    expect(openLocalUrl).not.toHaveBeenCalled()
    expect(host.querySelector('.quality-ok')?.textContent).toBe('Could not open the lead folder.')
  })

  describe('in a browser on the server Mac', () => {
    beforeEach(() => {
      setPageUrl(SERVER_URL)
    })

    it('asks the server to show the résumé and cover letter in Finder', async () => {
      const request = vi.fn(async (_url: string, _init?: RequestInit) =>
        jsonResponse({ ok: true, files: ['Resume.docx', 'Cover_Letter.docx'] }),
      )
      vi.stubGlobal('fetch', request)
      const host = await compose({ packageFolder: FOLDER })
      await click(button(host, 'Show résumé & cover letter'))
      expect(request).toHaveBeenCalledTimes(1)
      const [url, init] = request.mock.calls[0]
      expect(url).toBe('/api/reveal-package')
      expect(init?.method).toBe('POST')
      expect(JSON.parse(String(init?.body))).toEqual({ folder: FOLDER })
      expect(host.querySelector('.quality-ok')?.textContent).toBe(
        'Finder is showing the résumé and cover letter. Drag them onto the LinkedIn message.',
      )
      expect(openLocalUrl).not.toHaveBeenCalled()
    })

    it('says when the folder opened but the two files are not both in it', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ ok: true, files: [] })))
      const host = await compose({ packageFolder: FOLDER })
      await click(button(host, 'Show résumé & cover letter'))
      expect(host.querySelector('.quality-ok')?.textContent).toBe(
        'Opened the lead folder. The résumé and cover letter are not both in it yet.',
      )
      expect(openLocalUrl).not.toHaveBeenCalled()
    })

    it('falls back to the Finder helper link when the server refuses', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ ok: false, error: 'not found' }, false, 404)))
      const host = await compose({ packageFolder: FOLDER })
      await click(button(host, 'Show résumé & cover letter'))
      expect(openLocalUrl).toHaveBeenCalledTimes(1)
      const opened = new URL(vi.mocked(openLocalUrl).mock.calls[0][0])
      expect(opened.protocol).toBe('revealfolder:')
      expect(opened.searchParams.get('path')).toBe('~/Desktop/Resumes/2026/Globex/ML Engineer')
      expect(host.querySelector('.quality-ok')?.textContent).toBe('Opened the lead folder.')
    })

    it('falls back the same way when the server cannot be reached', async () => {
      vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
      const host = await compose({ packageFolder: FOLDER })
      await click(button(host, 'Show résumé & cover letter'))
      expect(openLocalUrl).toHaveBeenCalledTimes(1)
      expect(vi.mocked(openLocalUrl).mock.calls[0][0]).toContain('revealfolder://reveal?path=')
      expect(host.querySelector('.quality-ok')?.textContent).toBe('Opened the lead folder.')
    })
  })
})
