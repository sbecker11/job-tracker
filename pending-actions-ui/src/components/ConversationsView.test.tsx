import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ConversationsView } from './ConversationsView'
import type { OpenThread, ThreadMessage, ThreadSummary } from '../lib/conversations'
import type { ReplyPlan } from '../lib/links'
import type { GlobalSearchResult } from '../priorityQueue'

const THREAD_URL = 'https://www.linkedin.com/messaging/thread/2-abcDEF123/'
const REPLY = 'Hi Pat,\n\nHappy to talk this week.\n\nBest, Shawn\nshawn.becker@spexture.com'

function summary(over: Partial<ThreadSummary>): ThreadSummary {
  return {
    normalizedKey: 'acme::data engineer',
    company: 'Acme',
    title: 'Data Engineer',
    status: 'new',
    contactName: 'Pat Example',
    channel: 'linkedin',
    newestAt: '2026-11-03T10:00:00+00:00',
    newestDirection: 'inbound',
    unanswered: true,
    messageCount: 3,
    textMissingCount: 1,
    hasConversation: true,
    ...over,
  }
}

function message(over: Partial<ThreadMessage>): ThreadMessage {
  return {
    id: 1,
    at: '2026-11-01T10:00:00+00:00',
    direction: 'inbound',
    channel: 'linkedin',
    from: 'Pat Example',
    summary: '',
    body: '',
    automated: false,
    textMissing: false,
    ...over,
  }
}

const LINKEDIN_PLAN: ReplyPlan = {
  channel: 'linkedin',
  recipient: { name: 'Pat Example', email: '', phone: '', threadUrl: THREAD_URL, linkedinUrl: '', via: '' },
  subject: 'RE: Acme Data Engineer',
  hasRecruiter: true,
  recruiterOwned: true,
  routes: [{ kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true }],
}

const EMAIL_PLAN: ReplyPlan = {
  channel: 'email',
  recipient: { name: 'Sam Example', email: 'sam@globex.example', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
  subject: 'RE: Globex ML Engineer',
  hasRecruiter: true,
  recruiterOwned: true,
  routes: [{ kind: 'compose', channel: 'email', to: 'sam@globex.example' }],
}

const ACME = summary({})
const GLOBEX = summary({
  normalizedKey: 'globex::ml engineer',
  company: 'Globex',
  title: 'ML Engineer',
  contactName: 'Sam Example',
  channel: 'email',
  status: 'skipped',
  newestDirection: 'outbound',
  unanswered: false,
  textMissingCount: 0,
})

const OPEN: Record<string, OpenThread> = {
  [ACME.normalizedKey]: {
    thread: {
      ...ACME,
      messages: [
        message({ id: 1, body: 'Hi Shawn, I have a Data Engineer role.' }),
        message({ id: 2, at: '2026-11-02T09:59:00+00:00', direction: 'outbound', from: 'You', textMissing: true }),
        message({ id: 3, at: '2026-11-02T10:00:00+00:00', body: 'Thanks Shawn, the client is Acme.' }),
      ],
    },
    compose: { replyPlan: LINKEDIN_PLAN, draft: REPLY, theirMessage: 'Thanks Shawn, the client is Acme.' },
  },
  [GLOBEX.normalizedKey]: {
    thread: {
      ...GLOBEX,
      messages: [
        message({ id: 7, from: 'Sam Example', channel: 'email', body: 'Are you open to an ML Engineer role?' }),
        message({ id: 8, at: '2026-11-02T10:00:00+00:00', direction: 'outbound', from: 'You', channel: 'email', body: 'Hi Sam, yes.' }),
        message({ id: 9, at: '2026-11-04T10:00:00+00:00', channel: 'email', from: '', automated: true, body: 'Your application was viewed.' }),
      ],
    },
    compose: { replyPlan: EMAIL_PLAN, draft: 'Hi Sam,\n\n\n\nBest, Shawn\nshawn.becker@spexture.com' },
  },
  'hooli::sre': {
    thread: {
      ...summary({
        normalizedKey: 'hooli::sre',
        company: 'Hooli',
        title: 'SRE',
        contactName: 'Kim Example',
        channel: 'email',
        status: 'applied',
        newestAt: '',
        newestDirection: '',
        unanswered: false,
        messageCount: 0,
        textMissingCount: 0,
        hasConversation: false,
      }),
      messages: [],
    },
    compose: {
      replyPlan: { ...EMAIL_PLAN, recipient: { ...EMAIL_PLAN.recipient, name: 'Kim Example', email: 'kim@hooli.example' }, routes: [{ kind: 'compose', channel: 'email', to: 'kim@hooli.example' }] },
      draft: 'Hi Kim,\n\n\n\nBest, Shawn\nshawn.becker@spexture.com',
    },
  },
}

const INDEX: GlobalSearchResult[] = [
  { normalizedKey: ACME.normalizedKey, company: 'Acme', title: 'Data Engineer', tab: 'clarify' },
  { normalizedKey: 'hooli::sre', company: 'Hooli', title: 'SRE', recruiterName: 'Kim Example', status: 'applied', tab: 'archived' },
]

let host: HTMLDivElement
let root: Root
const loadThreads = vi.fn(async () => [ACME, GLOBEX])
const loadThread = vi.fn(async (key: string) => OPEN[key])
const save = vi.fn(async (_href: string) => {})
const onLeadChanged = vi.fn()

async function flush() {
  for (let i = 0; i < 5; i += 1) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

async function render(props: Partial<Parameters<typeof ConversationsView>[0]> = {}) {
  await act(async () => {
    root.render(
      <ConversationsView
        searchIndex={INDEX}
        loadThreads={loadThreads}
        loadThread={loadThread}
        save={save}
        onLeadChanged={onLeadChanged}
        {...props}
      />,
    )
  })
  await flush()
}

function rows(): HTMLButtonElement[] {
  return [...host.querySelectorAll<HTMLButtonElement>('.thread-row')]
}

function button(label: string): HTMLElement {
  const found = [...host.querySelectorAll<HTMLElement>('button, a.btn, span.btn')].find(
    (el) => el.textContent?.trim() === label,
  )
  if (!found) throw new Error(`no "${label}" button`)
  return found
}

async function click(el: Element) {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }))
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
  await flush()
}

async function type(el: HTMLTextAreaElement | HTMLInputElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await flush()
}

async function openRow(text: string) {
  const row = rows().find((r) => r.textContent?.includes(text))
  if (!row) throw new Error(`no row for ${text}`)
  await click(row)
}

beforeEach(() => {
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  document.execCommand = () => true
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  document.body.innerHTML = ''
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('ConversationsView list', () => {
  it('lists threads in the order given, with channel, unanswered, skipped and missing-text markers', async () => {
    await render()
    const [acme, globex] = rows()
    expect(rows()).toHaveLength(2)
    expect(acme.textContent).toContain('Pat Example')
    expect(acme.textContent).toContain('Acme — Data Engineer')
    expect(acme.querySelector('.channel-badge')?.textContent).toBe('LinkedIn')
    expect(acme.textContent).toContain('They wrote')
    expect(acme.textContent).toContain('Unanswered')
    expect(acme.textContent).toContain('Reply text missing')
    expect(acme.textContent).not.toContain('Skipped lead')
    expect(globex.querySelector('.channel-badge')?.textContent).toBe('Email')
    expect(globex.textContent).toContain('You wrote')
    expect(globex.textContent).toContain('Skipped lead')
    expect(globex.textContent).not.toContain('Unanswered')
    expect(host.textContent).toContain('2 of 2 conversations, newest first')
  })

  it('narrows the list with the text filter and the unanswered box', async () => {
    await render()
    const filter = host.querySelector<HTMLInputElement>('.conversations-filter')!
    await type(filter, 'globex')
    expect(rows().map((r) => r.textContent)).toHaveLength(1)
    expect(rows()[0].textContent).toContain('Sam Example')
    await type(filter, 'zzz')
    expect(rows()).toHaveLength(0)
    expect(host.textContent).toContain('No conversation matches that filter.')
    await type(filter, '')
    await click(host.querySelector<HTMLInputElement>('input[type="checkbox"]')!)
    expect(rows()).toHaveLength(1)
    expect(rows()[0].textContent).toContain('Pat Example')
  })

  it('shows the API error instead of an empty list', async () => {
    await render({ loadThreads: vi.fn(async () => Promise.reject(new Error('Could not reach the local API.'))) })
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Could not reach the local API.')
    expect(rows()).toHaveLength(0)
  })

  it('reads the list again when the page data is regenerated', async () => {
    await render({ refreshToken: 'a' })
    expect(loadThreads).toHaveBeenCalledTimes(1)
    await render({ refreshToken: 'b' })
    expect(loadThreads).toHaveBeenCalledTimes(2)
  })
})

describe('ConversationsView open thread', () => {
  it('shows the whole conversation, both sides, oldest first, with time and channel', async () => {
    await render()
    await openRow('Sam Example')
    expect(loadThread).toHaveBeenCalledWith(GLOBEX.normalizedKey)
    const messages = [...host.querySelectorAll('.thread-message')]
    expect(messages.map((m) => m.className)).toEqual([
      'thread-message inbound',
      'thread-message outbound',
      'thread-message note',
    ])
    expect(messages.map((m) => m.querySelector('.thread-message-from')?.textContent)).toEqual([
      'Sam Example',
      'You',
      'Automated mail',
    ])
    expect(messages[0].textContent).toContain('Are you open to an ML Engineer role?')
    expect(messages[1].textContent).toContain('Hi Sam, yes.')
    expect(messages.every((m) => m.querySelector('time')?.getAttribute('datetime'))).toBe(true)
    expect(messages[0].querySelector('.channel-badge')?.textContent).toBe('Email')
    expect(host.querySelector('.thread-head')?.textContent).toContain('Skipped lead')
  })

  it('puts the editable message and the one button row under the thread', async () => {
    await render()
    await openRow('Pat Example')
    const area = host.querySelector<HTMLTextAreaElement>('.thread-compose textarea')!
    expect(area.value).toBe(REPLY)
    expect(button('Copy message')).toBeTruthy()
    // Send message is on at once: it checks and copies the message itself.
    expect(button('Send message').className).not.toContain('disabled')
    expect(button('Message sent?')).toBeTruthy()
    expect(host.querySelector('.thread-compose')?.textContent).not.toContain('Latest received messages')
  })

  it('starts from the card draft when the lead has one and the thread is unanswered', async () => {
    await render({ cardDrafts: { [ACME.normalizedKey]: 'Hi Pat,\n\nCard draft.', [GLOBEX.normalizedKey]: 'not used' } })
    await openRow('Pat Example')
    expect(host.querySelector<HTMLTextAreaElement>('.thread-compose textarea')!.value).toBe('Hi Pat,\n\nCard draft.')
    await openRow('Sam Example')
    expect(host.querySelector<HTMLTextAreaElement>('.thread-compose textarea')!.value).toContain('Hi Sam,')
  })

  it('sends a LinkedIn thread only through LinkedIn, after the copy', async () => {
    await render()
    await openRow('Pat Example')
    await click(button('Copy message'))
    const anyway = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === 'Copy anyway')
    if (anyway) await click(anyway)
    const send = button('Send message') as HTMLAnchorElement
    expect(send.tagName).toBe('A')
    expect(send.getAttribute('href')).toBe(THREAD_URL)
    // No Gmail compose and no other route: the plan holds the LinkedIn thread only (ROUTE-3).
    expect(host.innerHTML).not.toContain('view=cm')
    expect(host.querySelectorAll('.secondary-actions > a')).toHaveLength(0)
    expect(host.querySelector('.card-print')).toBeNull()
  })

  it('logs the exact edited text through the logged-send post, then reads the thread again', async () => {
    const posted: Record<string, string>[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: { body?: string }) => {
        expect(url).toBe('/api/message-sent')
        posted.push(JSON.parse(init?.body || '{}') as Record<string, string>)
        return { ok: true, json: async () => ({ ok: true }) }
      }),
    )
    await render()
    await openRow('Pat Example')
    const edited = `${REPLY}\nP.S. Tuesday works.`
    await type(host.querySelector<HTMLTextAreaElement>('.thread-compose textarea')!, edited)
    loadThread.mockClear()
    loadThreads.mockClear()
    await click(button('Message sent?'))
    expect(posted).toEqual([
      {
        scheme: 'leadstatus',
        key: ACME.normalizedKey,
        status: 'new',
        sent_channel: 'linkedin',
        sent_message: edited,
      },
    ])
    expect(loadThread).toHaveBeenCalledWith(ACME.normalizedKey)
    expect(loadThreads).toHaveBeenCalled()
    expect(onLeadChanged).toHaveBeenCalledWith(ACME.normalizedKey)
  })

  it('shows an inferred reply in place and stores the pasted text on that row', async () => {
    await render()
    await openRow('Pat Example')
    const gap = host.querySelector('.thread-gap')!
    expect(gap.textContent).toContain('You replied on LinkedIn; text not recorded.')
    expect(gap.closest('.thread-message')?.className).toBe('thread-message outbound')
    await click(button('Paste the text'))
    const paste = gap.querySelector<HTMLTextAreaElement>('textarea')!
    expect((button('Save text') as HTMLButtonElement).disabled).toBe(true)
    await type(paste, '  Hi Pat, yes, W2 works.  ')
    loadThread.mockClear()
    await click(button('Save text'))
    expect(save).toHaveBeenCalledTimes(1)
    const href = new URL(save.mock.calls[0][0])
    expect(href.protocol).toBe('leadstatus:')
    expect(href.searchParams.get('key')).toBe(ACME.normalizedKey)
    expect(href.searchParams.get('fill_reply')).toBe('2')
    expect(href.searchParams.get('sent_message')).toBe('Hi Pat, yes, W2 works.')
    expect(href.searchParams.get('status')).toBeNull()
    expect(loadThread).toHaveBeenCalledWith(ACME.normalizedKey)
  })

  it('keeps the pasted text and shows why when the save fails', async () => {
    save.mockRejectedValueOnce(new Error('That reply already has its text.'))
    await render()
    await openRow('Pat Example')
    await click(button('Paste the text'))
    await type(host.querySelector<HTMLTextAreaElement>('.thread-gap textarea')!, 'Hi Pat, yes.')
    await click(button('Save text'))
    expect(host.querySelector('.thread-gap')?.textContent).toContain('That reply already has its text.')
    expect(host.querySelector<HTMLTextAreaElement>('.thread-gap textarea')!.value).toBe('Hi Pat, yes.')
  })

  it('opens a lead with no conversation so the first message can be written', async () => {
    await render()
    expect(host.textContent).not.toContain('Leads with no conversation yet')
    await type(host.querySelector<HTMLInputElement>('.conversations-filter')!, 'hooli')
    expect(host.textContent).toContain('Leads with no conversation yet')
    await openRow('Kim Example')
    expect(loadThread).toHaveBeenCalledWith('hooli::sre')
    expect(host.textContent).toContain('Nothing has been said on this lead yet.')
    expect(host.querySelector<HTMLTextAreaElement>('.thread-compose textarea')!.value).toContain('Hi Kim,')
    expect(host.querySelector('.thread-compose select')?.textContent).toContain('Write first — with message')
    expect(button('Message sent?')).toBeTruthy()
  })
})
