import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DeclineReasonsContext } from '../lib/declineReasons'
import type { MessageTarget, ReplyPlan, SenderInfo } from '../lib/links'
import { printLeadCard } from '../lib/printLeadCard'
import { button, choose, cleanup, click, findButton, jsonResponse, mount, OFFICE_URL, setPageUrl, type } from '../testing/dom'
import { replyPlan, THREAD_URL } from '../testing/fixtures'
import type { DeclineReason } from '../types'
import {
  ManageLeadForm,
  ManageLeadStatus,
  stepBadge,
  type DeclineTarget,
  type LeadSender,
  type ReplyTarget,
} from './ManageLeadStatus'

vi.mock('../lib/printLeadCard', () => ({ printLeadCard: vi.fn() }))

const KEY = 'globex::ml engineer'
const SIG = 'Best, Shawn\nshawn.becker@spexture.com'
const REPLY = `Hi Sam,\n\nHappy to talk this week.\n\n${SIG}`
const FOLLOWUP = `Hi Sam,\n\nChecking in on the ML Engineer role.\n\n${SIG}`
const THEIRS = 'Are you open to an ML Engineer role at Globex?'
const PHONE = '801-555-0142'

const REASONS: DeclineReason[] = [
  { code: 'not_a_fit', label: 'Not a fit', sentence: 'The role is not a match for my background.' },
  { code: 'onsite', label: 'Onsite only', sentence: 'I am only taking remote roles.' },
  { code: 'other', label: 'Other (write your own)', sentence: '' },
]
const DECLINE: DeclineTarget = {
  greeting: 'Hi Sam,\n\nThank you for reaching out.',
  closing: `I appreciate you thinking of me.\n\n${SIG}`,
}
const LETTER = `${DECLINE.greeting} ${REASONS[0].sentence} ${DECLINE.closing}`

function target(plan: Partial<ReplyPlan> = {}, sender: Partial<SenderInfo> = {}): MessageTarget {
  return {
    plan: replyPlan(plan),
    sender: { name: 'Sam Example', email: 'sam@globex.example', company: 'Globex', title: 'ML Engineer', ...sender },
  }
}

function reply(over: Partial<ReplyTarget> = {}): ReplyTarget {
  return { draft: REPLY, original: THEIRS, ...over }
}

type FormProps = Omit<Parameters<typeof ManageLeadForm>[0], 'normalizedKey'>

/** The form inside a card (`.priority-row`), with the page's decline reasons. */
async function form(props: FormProps = {}, reasons: DeclineReason[] = REASONS): Promise<HTMLDivElement> {
  const { host } = await mount(
    <DeclineReasonsContext.Provider value={reasons}>
      <div className="priority-row">
        <span className="priority-lead">Globex — ML Engineer</span>
        <ManageLeadForm normalizedKey={KEY} {...props} />
      </div>
    </DeclineReasonsContext.Provider>,
  )
  return host
}

function actionSelect(host: Element): HTMLSelectElement {
  return host.querySelector<HTMLSelectElement>('.manage-lead-action select')!
}

function draft(host: Element): HTMLTextAreaElement | null {
  return host.querySelector<HTMLTextAreaElement>('textarea.followup-edit')
}

/** The input or select under the form label that reads `label`. */
function field<T extends HTMLElement = HTMLInputElement>(host: Element, label: string): T {
  const found = [...host.querySelectorAll('label.manage-lead-field')].find(
    (l) => l.querySelector('span')?.textContent?.trim() === label,
  )
  const control = found?.querySelector<T>('input, select, textarea')
  if (!control) throw new Error(`no "${label}" field`)
  return control
}

function optionLabels(select: HTMLSelectElement): string[] {
  return [...select.querySelectorAll('option')].map((o) => o.textContent?.trim() || '')
}

function params(link: Element): URLSearchParams {
  return new URL(link.getAttribute('href') || '').searchParams
}

function scheme(link: Element): string {
  return new URL(link.getAttribute('href') || '').protocol
}

/** Stand-in for the page's server: remembers every body posted to /api/message-sent. */
function stubLoggedSend(): Record<string, string>[] {
  const posted: Record<string, string>[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: { body?: string }) => {
      expect(url).toBe('/api/message-sent')
      posted.push(JSON.parse(init?.body || '{}') as Record<string, string>)
      return jsonResponse({ ok: true })
    }),
  )
  return posted
}

/** A link click in happy-dom would try to open the href; the tests only read it. */
const stayOnPage = (e: Event) => {
  if (e.target instanceof Element && e.target.closest('a')) e.preventDefault()
}

let writeText: ReturnType<typeof vi.fn<(text: string) => Promise<void>>>

beforeEach(() => {
  setPageUrl(OFFICE_URL)
  document.execCommand = () => true
  document.addEventListener('click', stayOnPage)
  writeText = vi.fn(async (_text: string) => {})
  vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
})

afterEach(() => {
  cleanup()
  document.removeEventListener('click', stayOnPage)
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('Manage lead toggle', () => {
  it('renders nothing on a row without a lead key', async () => {
    const { host } = await mount(<ManageLeadStatus />)
    expect(host.innerHTML).toBe('')
  })

  it('opens the form, where Save stays off until a status is chosen', async () => {
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} />)
    expect(host.querySelector('.manage-lead-form')).toBeNull()
    await click(button(host, 'Manage lead ▾'))
    expect(button(host, 'Manage lead ▲')).toBeTruthy()
    expect(host.querySelector('.lead-panel-title')?.textContent).toBe('Manage Lead')
    const apply = button(host, 'Save')
    expect(apply.tagName).toBe('SPAN')
    expect(apply.className).toContain('disabled')
    expect(apply.title).toBe('Choose a status first')
    await click(button(host, 'Manage lead ▲'))
    expect(host.querySelector('.manage-lead-form')).toBeNull()
  })

  it('applies the chosen status through the set-lead-status helper and tells the caller which', async () => {
    const onApplied = vi.fn()
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} onApplied={onApplied} />)
    await click(button(host, 'Manage lead ▾'))
    await choose(actionSelect(host), 'applied')
    const apply = button(host, 'Save')
    expect(apply.tagName).toBe('A')
    expect(scheme(apply)).toBe('leadstatus:')
    expect(Object.fromEntries(params(apply))).toEqual({ key: KEY, status: 'applied' })
    await click(apply)
    expect(onApplied).toHaveBeenCalledTimes(1)
    expect(onApplied).toHaveBeenCalledWith('applied')
    const done = button(host, 'Saved ✓')
    expect(done.className).toContain('muted')
  })

  it.each([
    ['skipped:no_response', 'Closed - no recruiter response'],
    ['skipped:not_interested', 'Closed - not interested'],
    ['skipped:position_filled', 'Closed - position filled'],
  ])('closes a lead with %s as skipped, with that reason', async (value, reason) => {
    const onApplied = vi.fn()
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} onApplied={onApplied} />)
    await click(button(host, 'Manage lead ▾'))
    await choose(actionSelect(host), value)
    const apply = button(host, 'Save')
    expect(Object.fromEntries(params(apply))).toEqual({ key: KEY, status: 'skipped', reason })
    await click(apply)
    expect(onApplied).toHaveBeenCalledWith('skipped')
  })

  it('says to regenerate when nobody is listening for the change, and forgets the tick on a new choice', async () => {
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} />)
    await click(button(host, 'Manage lead ▾'))
    await choose(actionSelect(host), 'interviewing')
    await click(button(host, 'Save'))
    expect(button(host, 'Saved ✓ — Regenerate to see it')).toBeTruthy()
    await choose(actionSelect(host), 'rejected')
    expect(params(button(host, 'Save')).get('status')).toBe('rejected')
  })

  it('Cancel closes the form', async () => {
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} />)
    await click(button(host, 'Manage lead ▾'))
    await choose(actionSelect(host), 'hired')
    await click(button(host, 'Cancel'))
    expect(host.querySelector('.manage-lead-form')).toBeNull()
    expect(button(host, 'Manage lead ▾')).toBeTruthy()
  })

  it('shows the current status by its label, leaves it out of the list, and offers Reopen on a closed lead', async () => {
    const { host } = await mount(<ManageLeadStatus normalizedKey={KEY} currentStatus="skipped" />)
    await click(button(host, 'Manage lead ▾'))
    expect(host.querySelector('.manage-lead-current')?.textContent).toBe('Current status: Closed - skipped')
    const select = actionSelect(host)
    expect(select.querySelector('optgroup[label="Undo"] option')?.textContent).toBe('Reopen')
    expect(select.querySelector('option[value="skipped"]')).toBeNull()
    expect(select.querySelector('optgroup[label="Send a message"]')).toBeNull()
    await choose(select, 'reopened')
    expect(params(button(host, 'Save')).get('status')).toBe('reopened')
  })

  it('offers no Reopen on an open lead, and shows a status it has no label for as stored', async () => {
    const { host, rerender } = await mount(<ManageLeadStatus normalizedKey={KEY} currentStatus="applied" />)
    await click(button(host, 'Manage lead ▾'))
    expect(host.querySelector('.manage-lead-current')?.textContent).toBe('Current status: Applied')
    expect(actionSelect(host).querySelector('optgroup[label="Undo"]')).toBeNull()
    expect(optionLabels(actionSelect(host))).toEqual([
      'Choose…',
      'Following up',
      'Interviewing',
      'Offered',
      'Accepted',
      'Started',
      'Rejected',
      'Unavailable',
      'Hired',
      'Closed - skipped',
      'Closed - no recruiter response',
      'Closed - not interested',
      'Closed - position filled',
      'Deleted',
    ])
    await rerender(<ManageLeadStatus normalizedKey={KEY} currentStatus="on_hold" />)
    expect(host.querySelector('.manage-lead-current')?.textContent).toBe('Current status: on_hold')
  })
})

describe('stepBadge', () => {
  it('shows the step number, hidden from screen readers', async () => {
    const { host } = await mount(<p>{stepBadge(2)} Send it</p>)
    const badge = host.querySelector('.step-badge')!
    expect(badge.textContent).toBe('2')
    expect(badge.getAttribute('aria-hidden')).toBe('true')
  })
})

describe('Manage Lead form: reply', () => {
  it('starts on "Reply — with message" with the draft, under the recruiter message it answers', async () => {
    const host = await form({ message: target(), reply: reply() })
    expect(actionSelect(host).value).toBe('__reply__')
    expect(actionSelect(host).querySelector('optgroup[label="Send a message"]')?.textContent).toBe('Reply — with message')
    expect(host.querySelector('.followup-preview label span')?.textContent).toBe(
      'Your reply message — edit before sending if you like',
    )
    expect(draft(host)!.value).toBe(REPLY)
    const received = [...host.querySelectorAll('details.original-message')]
    expect(received).toHaveLength(1)
    expect(received[0].querySelector('summary')?.textContent).toBe('recruiter')
    expect(received[0].querySelector('pre')?.textContent).toBe(THEIRS)
    // A message form has its own buttons; Save and Cancel belong to the plain status change.
    expect(findButton(host, 'Save')).toBeUndefined()
    expect(findButton(host, 'Cancel')).toBeUndefined()
  })

  it('names who wrote the message when the card knows', async () => {
    const host = await form({ message: target(), reply: reply({ from: 'Sam Example' }) })
    expect(host.querySelector('details.original-message summary')?.textContent).toBe('Sam Example')
  })

  it('calls it a first message when nothing has been said on the lead', async () => {
    const host = await form({ message: target(), reply: reply({ firstMessage: true, original: '' }) })
    expect(actionSelect(host).querySelector('option[value="__reply__"]')?.textContent).toBe('Write first — with message')
    expect(host.querySelector('.followup-preview label span')?.textContent).toContain('Your first message')
    expect(host.textContent).not.toContain('Latest received messages')
  })

  it('logs the edited reply under the status the lead already has, and tells the card', async () => {
    const posted = stubLoggedSend()
    const onSent = vi.fn()
    const onApplied = vi.fn()
    const host = await form({ message: target(), reply: reply({ onSent }), currentStatus: 'interviewing', onApplied })
    const edited = `${REPLY}\nP.S. Tuesday works.`
    await type(draft(host)!, edited)
    await click(button(host, 'Message sent?'))
    expect(posted).toEqual([
      { scheme: 'leadstatus', key: KEY, status: 'interviewing', sent_channel: 'email', sent_message: edited },
    ])
    expect(onSent).toHaveBeenCalledTimes(1)
    expect(onApplied).not.toHaveBeenCalled()
    expect(button(host, 'Message sent ✓')).toBeTruthy()
  })

  it('offers no message when there is no draft or nobody to send it to', async () => {
    const noDraft = await form({ message: target(), reply: reply({ draft: '' }) }, [])
    expect(actionSelect(noDraft).value).toBe('')
    expect(actionSelect(noDraft).querySelector('optgroup[label="Send a message"]')).toBeNull()
    expect(draft(noDraft)).toBeNull()
    cleanup()
    const noTarget = await form({ reply: reply(), followupDraft: FOLLOWUP, decline: DECLINE })
    expect(actionSelect(noTarget).querySelector('optgroup[label="Send a message"]')).toBeNull()
    expect(actionSelect(noTarget).querySelector('option[value="following_up"]')?.textContent).toBe('Following up')
  })

  it('shows the package buttons with a reply, where the résumé can go along', async () => {
    const onPackageSent = vi.fn()
    const host = await form({
      message: target(),
      reply: reply(),
      packageSentHref: 'mps://mark?key=globex',
      onPackageSent,
      packageFolder: 'Globex/ML_Engineer',
    })
    expect(button(host, 'Show résumé & cover letter')).toBeTruthy()
    const sent = button(host, 'Package sent?')
    expect(sent.getAttribute('href')).toBe('mps://mark?key=globex')
    await click(sent)
    expect(onPackageSent).toHaveBeenCalledTimes(1)
    expect(button(host, 'Package sent ✓')).toBeTruthy()
  })
})

describe('Manage Lead form: follow up', () => {
  it('lists each follow-up kind with its own draft, request JD first, and logs which one was sent', async () => {
    const host = await form({
      message: target(),
      followupDraft: FOLLOWUP,
      followupOptions: [
        { kind: 'clarify_terms', label: 'clarify terms', text: 'Hi Pat,\n\nCould you confirm the rate?' },
        { kind: 'request_jd', label: 'request full JD', text: 'Hi Pat,\n\nCould you send the full job description?' },
      ],
    })
    const labels = [...actionSelect(host).querySelectorAll('optgroup[label="Send a message"] option')].map((o) => o.textContent)
    expect(labels).toEqual([
      'Follow up — request full JD',
      'Follow up — check in on status',
      'Follow up — clarify terms',
    ])
    await choose(actionSelect(host), 'following_up:request_jd')
    expect(host.querySelector<HTMLTextAreaElement>('textarea.followup-edit')!.value).toBe(
      'Hi Pat,\n\nCould you send the full job description?',
    )
    await choose(actionSelect(host), 'following_up:clarify_terms')
    expect(host.querySelector<HTMLTextAreaElement>('textarea.followup-edit')!.value).toBe('Hi Pat,\n\nCould you confirm the rate?')
  })

  it('starts on Follow up when the card says one is due, and logs it as following_up', async () => {
    const posted = stubLoggedSend()
    const onApplied = vi.fn()
    const host = await form({
      message: target(),
      followupDraft: FOLLOWUP,
      initialStatus: 'following_up',
      currentStatus: 'applied',
      onApplied,
    })
    expect(actionSelect(host).value).toBe('following_up')
    const followOptions = [...actionSelect(host).querySelectorAll('option[value="following_up"]')]
    expect(followOptions.map((o) => o.textContent)).toEqual(['Follow up — check in on status'])
    expect(host.querySelector('.followup-preview label span')?.textContent).toContain('Your follow-up message')
    expect(draft(host)!.value).toBe(FOLLOWUP)
    await click(button(host, 'Message sent?'))
    expect(posted).toEqual([
      { scheme: 'leadstatus', key: KEY, status: 'following_up', sent_channel: 'email', sent_message: FOLLOWUP },
    ])
    expect(onApplied).toHaveBeenCalledTimes(1)
  })

  it('Cancel puts the choice and the edited draft back, then lets the caller close the form', async () => {
    const onCancel = vi.fn()
    const host = await form({ message: target(), followupDraft: FOLLOWUP, initialStatus: 'following_up', onCancel })
    await type(draft(host)!, 'Something half written')
    await choose(actionSelect(host), 'applied')
    expect(draft(host)).toBeNull()
    await click(button(host, 'Cancel'))
    expect(onCancel).toHaveBeenCalledTimes(1)
    expect(actionSelect(host).value).toBe('following_up')
    expect(draft(host)!.value).toBe(FOLLOWUP)
  })
})

describe('Manage Lead form: decline', () => {
  it('builds the letter from the greeting, the chosen reason and the closing', async () => {
    const host = await form({ message: target(), decline: DECLINE })
    expect(actionSelect(host).value).toBe('')
    await choose(actionSelect(host), '__decline__')
    const reason = field<HTMLSelectElement>(host, 'Reason')
    expect(optionLabels(reason)).toEqual(['Not a fit', 'Onsite only', 'Other (write your own)'])
    expect(reason.value).toBe('not_a_fit')
    expect(host.querySelector('.followup-preview label span')?.textContent).toContain('Your decline message')
    expect(draft(host)!.value).toBe(LETTER)
    await choose(reason, 'onsite')
    expect(draft(host)!.value).toBe(`${DECLINE.greeting} I am only taking remote roles. ${DECLINE.closing}`)
  })

  it('logs the letter as edited with the reason, and closes the card', async () => {
    const posted = stubLoggedSend()
    const onClosed = vi.fn()
    const host = await form({ message: target(), decline: { ...DECLINE, onClosed } })
    await choose(actionSelect(host), '__decline__')
    const edited = `${LETTER}\nP.S. Keep me in mind for remote work.`
    await type(draft(host)!, edited)
    await click(button(host, 'Message sent?'))
    expect(posted).toEqual([
      { scheme: 'declinelead', key: KEY, reason: 'not_a_fit', channel: 'email', letter_text: edited },
    ])
    expect(onClosed).toHaveBeenCalledTimes(1)
  })

  it('picking another reason drops the edits and writes the letter again', async () => {
    const host = await form({ message: target(), decline: DECLINE })
    await choose(actionSelect(host), '__decline__')
    await type(draft(host)!, 'My own words.')
    expect(draft(host)!.value).toBe('My own words.')
    await choose(field<HTMLSelectElement>(host, 'Reason'), 'onsite')
    expect(draft(host)!.value).toContain('I am only taking remote roles.')
    expect(draft(host)!.value).not.toContain('My own words.')
  })

  it('"Skip without message" closes the lead with the reason and logs no letter', async () => {
    const onClosed = vi.fn()
    const host = await form({ message: target(), decline: { ...DECLINE, onClosed } })
    await choose(actionSelect(host), '__decline__')
    const skip = button(host, 'Skip without message')
    expect(scheme(skip)).toBe('declinelead:')
    expect(Object.fromEntries(params(skip))).toEqual({ key: KEY, reason: 'not_a_fit', letter: '0' })
    await click(skip)
    expect(onClosed).toHaveBeenCalledTimes(1)
    expect(button(host, 'Skipped ✓').className).toContain('done')
    // A different reason is a different skip: the tick goes away.
    await choose(field<HTMLSelectElement>(host, 'Reason'), 'onsite')
    expect(params(button(host, 'Skip without message')).get('reason')).toBe('onsite')
  })

  it('"Other" needs a reason typed before anything can be sent or skipped', async () => {
    const posted = stubLoggedSend()
    const host = await form({ message: target(), decline: DECLINE })
    await choose(actionSelect(host), '__decline__')
    await choose(field<HTMLSelectElement>(host, 'Reason'), 'other')
    const custom = field(host, 'Custom reason')
    expect(custom.placeholder).toContain('Required')
    expect(draft(host)).toBeNull()
    expect(findButton(host, 'Skip without message')).toBeUndefined()
    await type(custom, '   ')
    expect(draft(host)).toBeNull()
    await type(custom, 'The contract is too short for me.')
    expect(draft(host)!.value).toBe(`${DECLINE.greeting} The contract is too short for me. ${DECLINE.closing}`)
    expect(Object.fromEntries(params(button(host, 'Skip without message')))).toEqual({
      key: KEY,
      reason: 'other',
      note: 'The contract is too short for me.',
      letter: '0',
    })
    await click(button(host, 'Message sent?'))
    expect(posted).toEqual([
      {
        scheme: 'declinelead',
        key: KEY,
        reason: 'other',
        note: 'The contract is too short for me.',
        channel: 'email',
        letter_text: draft(host)!.value,
      },
    ])
  })

  it('with no recruiter to write to, only the skip is offered', async () => {
    const host = await form({ message: target({ hasRecruiter: false }), decline: DECLINE })
    await choose(actionSelect(host), '__decline__')
    expect(draft(host)).toBeNull()
    expect(findButton(host, 'Message sent?')).toBeUndefined()
    expect(button(host, 'Skip without message')).toBeTruthy()
  })

  it('is not offered when the page has no decline reasons', async () => {
    const host = await form({ message: target(), decline: DECLINE }, [])
    expect(actionSelect(host).querySelector('option[value="__decline__"]')).toBeNull()
  })

  it('leaves the package buttons out: no résumé goes with a decline', async () => {
    const host = await form({
      message: target(),
      decline: DECLINE,
      followupDraft: FOLLOWUP,
      initialStatus: 'following_up',
      packageSentHref: 'mps://mark?key=globex',
      packageFolder: 'Globex/ML_Engineer',
    })
    expect(button(host, 'Package sent?')).toBeTruthy()
    await choose(actionSelect(host), '__decline__')
    expect(draft(host)!.value).toBe(LETTER)
    expect(findButton(host, 'Package sent?')).toBeUndefined()
    expect(findButton(host, 'Show résumé & cover letter')).toBeUndefined()
  })
})

const ROBIN_PLAN = replyPlan({
  recipient: { name: 'Robin Example', email: 'robin@globex.example', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
  routes: [{ kind: 'compose', channel: 'email', to: 'robin@globex.example' }],
})

function senders(): LeadSender[] {
  return [
    {
      id: 11,
      name: 'Sam Example',
      role: 'recruiter',
      primary: true,
      latestAt: '2026-11-04T10:00:00+00:00',
      messages: [
        { at: '2026-11-04T10:00:00+00:00', summary: 'Rate question', body: 'Sam, newest: what band works?' },
        { at: '2026-11-01T10:00:00+00:00', summary: '', body: 'Sam, oldest: first pitch.' },
      ],
    },
    {
      id: 12,
      name: 'Robin Example',
      role: 'hiring_manager',
      primary: false,
      latestAt: '2026-11-03T10:00:00+00:00',
      messages: [
        { at: '2026-11-03T10:00:00+00:00', summary: '', body: 'Robin here. Reach me at robin.direct@globex.example.' },
        { at: '2026-11-02T10:00:00+00:00', summary: 'Intro', body: 'Robin, earlier: hello.' },
      ],
      replyPlan: ROBIN_PLAN,
    },
    { id: 13, name: 'Kit Example', role: 'recruiter', primary: false, latestAt: '', messages: [], replyPlan: ROBIN_PLAN },
  ]
}

const when = (at: string) =>
  new Date(at).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })

describe('Manage Lead form: several contacts on one lead', () => {
  it('lists the three newest received messages across contacts, newest first and open', async () => {
    const host = await form({ message: target(), reply: reply(), senders: senders() })
    expect(host.querySelector('.manage-lead-section-title')?.textContent).toBe('Latest received messages')
    const received = [...host.querySelectorAll<HTMLDetailsElement>('details.original-message')]
    expect(received.map((d) => d.querySelector('pre')?.textContent)).toEqual([
      'Sam, newest: what band works?',
      'Robin here. Reach me at robin.direct@globex.example.',
      'Robin, earlier: hello.',
    ])
    expect(received.map((d) => d.open)).toEqual([true, false, false])
    expect(received[0].querySelector('summary')?.textContent).toBe(
      `Sam Example · ${when('2026-11-04T10:00:00+00:00')} — Rate question`,
    )
    expect(received[1].querySelector('summary')?.textContent).toBe(`Robin Example · ${when('2026-11-03T10:00:00+00:00')}`)
    expect(host.textContent).not.toContain('Sam, oldest: first pitch.')
  })

  it('Save contact follows the contact that is picked, not the one the form opened with', async () => {
    const host = await form({ message: target(), reply: reply(), senders: senders() })
    expect(field(host, 'Name').value).toBe('Sam Example')
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '12')
    // Robin's own newest message carries a direct address; Sam's name must be gone.
    expect(field(host, 'Name').value).toBe('Robin Example')
    await type(field(host, 'Phone'), '801-555-0177')
    expect(Object.fromEntries(params(button(host, 'Save contact')))).toEqual({
      key: KEY,
      contact_name: 'Robin Example',
      contact_phone: '801-555-0177',
      contact_role: 'recruiter',
    })
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '11')
    expect(field(host, 'Name').value).toBe('Sam Example')
    expect(field(host, 'Phone').value).toBe('')
  })

  it('labels each contact with their role and when they last wrote', async () => {
    const list = senders()
    list[1].latestAt = 'yesterday'
    const host = await form({ message: target(), reply: reply(), senders: list })
    const contact = field<HTMLSelectElement>(host, 'Sender/contact:')
    expect(contact.value).toBe('11')
    expect(optionLabels(contact)).toEqual([
      `Sam Example — last wrote ${when('2026-11-04T10:00:00+00:00')}`,
      'Robin Example (hiring manager) — last wrote yesterday',
      'Kit Example — no messages yet',
    ])
  })

  it('writing to another contact re-greets every draft and sends to their address', async () => {
    const posted = stubLoggedSend()
    const host = await form({
      message: target(),
      reply: reply(),
      followupDraft: FOLLOWUP,
      decline: DECLINE,
      senders: senders(),
    })
    expect(host.querySelector('.send-to')?.textContent).toContain('sam@globex.example')
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '12')
    expect(draft(host)!.value).toBe(REPLY.replace('Hi Sam,', 'Hi Robin,'))
    const sendTo = host.querySelector('.send-to')!
    expect(sendTo.textContent).toContain('Robin Example')
    expect(sendTo.textContent).toContain('robin@globex.example')
    expect(sendTo.textContent).not.toContain('sam@globex.example')
    // The sender searches are about Robin now.
    expect(host.querySelector('.sender-search-links a')?.textContent).toBe('Gmail: robin@globex.example')
    await choose(actionSelect(host), 'following_up')
    expect(draft(host)!.value).toBe(FOLLOWUP.replace('Hi Sam,', 'Hi Robin,'))
    await choose(actionSelect(host), '__decline__')
    expect(draft(host)!.value).toBe(LETTER.replace('Hi Sam,', 'Hi Robin,'))
    await click(button(host, 'Message sent?'))
    expect(posted[0].letter_text).toBe(LETTER.replace('Hi Sam,', 'Hi Robin,'))
  })

  it('going back to the primary contact greets them again, in an edited letter too', async () => {
    const host = await form({ message: target(), reply: reply(), decline: DECLINE, senders: senders() })
    await choose(actionSelect(host), '__decline__')
    await type(draft(host)!, 'Hi Sam,\n\nNot this time.')
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '12')
    expect(draft(host)!.value).toBe('Hi Robin,\n\nNot this time.')
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '11')
    expect(draft(host)!.value).toBe('Hi Sam,\n\nNot this time.')
    await choose(actionSelect(host), '__reply__')
    expect(draft(host)!.value).toBe(REPLY)
  })

  it('a contact who has not written cannot be replied to: the form moves to Follow up', async () => {
    const host = await form({ message: target(), reply: reply(), followupDraft: FOLLOWUP, senders: senders() })
    expect(actionSelect(host).value).toBe('__reply__')
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '13')
    expect(actionSelect(host).value).toBe('following_up')
    expect(actionSelect(host).querySelector('option[value="__reply__"]')).toBeNull()
    expect(draft(host)!.value).toBe(FOLLOWUP.replace('Hi Sam,', 'Hi Kit,'))
  })

  it('and with no follow-up draft either, the form goes back to "Choose…"', async () => {
    const host = await form({ message: target(), reply: reply(), senders: senders() })
    await choose(field<HTMLSelectElement>(host, 'Sender/contact:'), '13')
    expect(actionSelect(host).value).toBe('')
    expect(draft(host)).toBeNull()
    expect(button(host, 'Save').className).toContain('disabled')
  })

  it('says so when no contact has written yet', async () => {
    const quiet = senders().map((s) => ({ ...s, latestAt: '', messages: [] }))
    const host = await form({ message: target(), reply: reply(), senders: quiet })
    expect(host.querySelector('.empty-hint')?.textContent).toBe('No messages received on this lead yet.')
    expect(host.querySelectorAll('details.original-message')).toHaveLength(0)
    expect(actionSelect(host).value).toBe('')
  })

  it('under a conversation thread, leaves out the received list and the card Print button', async () => {
    const host = await form({ message: target(), reply: reply(), senders: senders(), inThread: true })
    expect(host.textContent).not.toContain('Latest received messages')
    expect(host.textContent).not.toContain('Sender/contact:')
    expect(draft(host)!.value).toBe(REPLY)
    expect(host.querySelector('.card-print')).toBeNull()
  })
})

describe('Manage Lead form: More options', () => {
  it('shows who the message goes to, each part with its own Copy', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const host = await form({ message: target(), reply: reply() })
    const box = host.querySelector('.send-to')!
    expect(box.querySelector('.send-to-title')?.textContent).toBe('Send to — email')
    const rows = [...box.querySelectorAll('.send-to-row')]
    expect(rows.map((r) => r.querySelector('.send-to-label')?.textContent)).toEqual(['Name', 'To', 'Subject'])
    expect(rows.map((r) => r.querySelector('.send-to-value')?.textContent)).toEqual([
      'Sam Example',
      'sam@globex.example',
      'RE: Globex ML Engineer',
    ])
    await click(button(rows[1], 'Copy'))
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith('sam@globex.example')
    expect(button(rows[1], 'Copied')).toBeTruthy()
    expect(button(rows[0], 'Copy')).toBeTruthy()
    await act(async () => {
      vi.advanceTimersByTime(1500)
    })
    expect(button(rows[1], 'Copy')).toBeTruthy()
  })

  it('still answers the Copy click when the browser blocks the clipboard', async () => {
    writeText.mockRejectedValueOnce(new Error('NotAllowedError'))
    const host = await form({ message: target(), reply: reply() })
    const row = host.querySelector('.send-to-row')!
    await click(button(row, 'Copy'))
    expect(writeText).toHaveBeenCalledWith('Sam Example')
    expect(button(row, 'Copied')).toBeTruthy()
  })

  it('notes where the address was found when it did not come from the recruiter', async () => {
    const plan = replyPlan()
    const host = await form({
      message: target({ recipient: { ...plan.recipient, via: 'their signature' } }),
      reply: reply(),
    })
    expect(host.querySelector('.send-to-title')?.textContent).toBe('Send to — email (found via their signature)')
  })

  it('with no way to send, lists what to copy by hand and keeps Send off', async () => {
    const host = await form({ message: target({ routes: [], channel: 'other' }), reply: reply() })
    expect(host.querySelector('.send-to-title')?.textContent).toBe(
      'Send to — no email, LinkedIn or phone found; copy these into your email or LinkedIn',
    )
    expect([...host.querySelectorAll('.send-to-label')].map((l) => l.textContent)).toEqual(['Name', 'Subject'])
    const send = button(host, 'Send message')
    expect(send.className).toContain('disabled')
    expect(send.title).toBe('No email, LinkedIn or phone found')
    expect(host.querySelector<HTMLSelectElement>('.sent-via select')!.value).toBe('other')
  })

  it('a text route shows the phone, and Send hands the reply to the SendText helper, which logs it', async () => {
    const plan = replyPlan()
    const onSent = vi.fn()
    const host = await form({
      message: target(
        { channel: 'sms', recipient: { ...plan.recipient, phone: PHONE }, routes: [{ kind: 'text', channel: 'other', to: PHONE }] },
        { phone: PHONE },
      ),
      reply: reply({ onSent }),
      currentStatus: 'applied',
    })
    expect(host.querySelector('.send-to-title')?.textContent).toBe('Send to — text')
    expect([...host.querySelectorAll('.send-to-label')].map((l) => l.textContent)).toEqual(['Name', 'Phone'])
    expect(host.querySelector<HTMLSelectElement>('.sent-via select')!.value).toBe('other')
    await click(button(host, 'Copy message'))
    const send = button(host, 'Send message')
    expect(scheme(send)).toBe('sendtext:')
    expect(Object.fromEntries(params(send))).toEqual({
      key: KEY,
      to: PHONE,
      name: 'Sam Example',
      message: REPLY,
      status: 'applied',
    })
    expect(send.getAttribute('target')).toBeNull()
    await click(send)
    expect(onSent).toHaveBeenCalledTimes(1)
    expect(button(host, 'Message sent ✓')).toBeTruthy()
  })

  it('a texted follow-up is logged as following_up, a texted decline with its reason', async () => {
    const plan = replyPlan()
    const host = await form({
      message: target({ recipient: { ...plan.recipient, phone: PHONE }, routes: [{ kind: 'text', channel: 'other', to: PHONE }] }),
      followupDraft: FOLLOWUP,
      initialStatus: 'following_up',
      decline: DECLINE,
    })
    await click(button(host, 'Copy message'))
    expect(params(button(host, 'Send message')).get('status')).toBe('following_up')
    await choose(actionSelect(host), '__decline__')
    await choose(field<HTMLSelectElement>(host, 'Reason'), 'other')
    await type(field(host, 'Custom reason'), 'The commute is too far.')
    await click(button(host, 'Copy message'))
    const sent = params(button(host, 'Send message'))
    expect(sent.get('decline_reason')).toBe('other')
    expect(sent.get('decline_note')).toBe('The commute is too far.')
    expect(sent.get('status')).toBeNull()
    expect(sent.get('message')).toBe(draft(host)!.value)
  })

  it('keeps the other ways to send as links, and logs the message under the one that was used', async () => {
    const posted = stubLoggedSend()
    const host = await form({
      message: target({
        channel: 'linkedin',
        routes: [
          { kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true },
          { kind: 'compose', channel: 'email', to: 'sam@globex.example' },
          { kind: 'call', channel: 'other', to: PHONE },
        ],
      }),
      reply: reply(),
    })
    const via = host.querySelector<HTMLSelectElement>('.sent-via select')!
    expect(optionLabels(via)).toEqual(['LinkedIn', 'Email', 'Text', 'Other'])
    expect(via.value).toBe('linkedin')
    const others = [...host.querySelectorAll<HTMLElement>('.secondary-actions > a, .secondary-actions > button')]
    expect(others.map((a) => a.textContent)).toEqual(['Email Sam', 'Call Sam'])

    // A call cannot carry the message: it is copied to use as talking points.
    expect(others[1].getAttribute('href')).toBe('tel:8015550142')
    await click(others[1])
    expect(writeText).toHaveBeenCalledWith(REPLY)
    expect(via.value).toBe('other')

    // Email is never a Gmail link: picking it makes it the main route, which
    // the page sends itself from the Spexture address.
    expect(others[0].tagName).toBe('BUTTON')
    await click(others[0])
    expect(via.value).toBe('email')
    expect(host.querySelector('.send-how')?.textContent).toBe('sends from shawn.becker@spexture.com')
    expect(findButton(host, 'Email Sam')).toBeUndefined()
    expect(host.querySelector('a[href*="mail.google.com/mail/u/1/?"]')).toBeNull()
    await click(button(host, 'Copy message'))
    await click(button(host, 'Send message'))
    expect(host.querySelector('.send-confirm p')?.textContent).toContain(
      'Send this message to sam@globex.example from shawn.becker@spexture.com?',
    )

    await choose(via, 'sms')
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.sent_channel)).toEqual(['sms'])
  })

  it('opening the main route puts "Sent via" back on that route', async () => {
    const host = await form({
      message: target({
        channel: 'linkedin',
        routes: [
          { kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true },
          { kind: 'call', channel: 'other', to: PHONE },
        ],
      }),
      reply: reply(),
    })
    const via = host.querySelector<HTMLSelectElement>('.sent-via select')!
    await click(button(host, 'Call Sam'))
    expect(via.value).toBe('other')
    await click(button(host, 'Copy message'))
    const send = button(host, 'Send message')
    expect(send.getAttribute('href')).toBe(THREAD_URL)
    await click(send)
    expect(via.value).toBe('linkedin')
  })

  it('offers a call when a phone is known and the plan has no call route', async () => {
    const host = await form({ message: target({}, { phone: PHONE }), reply: reply() })
    const call = button(host, 'Call Sam')
    expect(call.getAttribute('href')).toBe('tel:8015550142')
    expect(call.title).toContain('talking points')
    cleanup()
    const nameless = await form({ message: target({}, { name: '', phone: PHONE }), reply: reply() })
    expect(button(nameless, `Call ${PHONE}`).getAttribute('href')).toBe('tel:8015550142')
    cleanup()
    const noPhone = await form({ message: target(), reply: reply() })
    expect(noPhone.querySelector('a[href^="tel:"]')).toBeNull()
  })

  it('Print hands the whole card to the print preview', async () => {
    const host = await form({ message: target(), reply: reply() })
    await click(button(host, 'Print'))
    expect(printLeadCard).toHaveBeenCalledTimes(1)
    expect(printLeadCard).toHaveBeenCalledWith(host.querySelector('.priority-row'))
  })

  it('Print does nothing when the form is not on a card', async () => {
    const { host } = await mount(<ManageLeadForm normalizedKey={KEY} message={target()} reply={reply()} />)
    await click(button(host, 'Print'))
    expect(printLeadCard).not.toHaveBeenCalled()
  })
})

describe('Manage Lead form: search for the sender and save a contact', () => {
  const SIGNED =
    'Thanks,\nSam Example\nsam.direct@globex.example | 801-555-0199\nhttps://www.linkedin.com/in/sam-example-0199'

  it('offers the searches the known details allow', async () => {
    const host = await form({ message: target(), reply: reply() })
    const links = [...host.querySelectorAll<HTMLAnchorElement>('.sender-search-links a')]
    expect(links.map((a) => a.textContent)).toEqual([
      'Gmail: sam@globex.example',
      'LinkedIn: sender',
      'Web: sender',
      'Web: email',
      'Web: company + role',
      'LinkedIn Jobs: role',
    ])
    expect(new URL(links[1].href).searchParams.get('keywords')).toBe('Sam Example Globex')
    expect(links.every((a) => a.target === '_blank')).toBe(true)
    expect(host.querySelector('.sender-search summary')?.textContent).toBe(
      'Wrong or missing recipient? Search for sender',
    )
    cleanup()
    const unknown = await form({
      message: target({}, { name: '', email: '', company: '', title: '' }),
      reply: reply(),
    })
    expect(unknown.querySelector('.sender-search-links')).toBeNull()
  })

  it('fills in the email, phone and LinkedIn found in their message, ready to save', async () => {
    const host = await form({ message: target({}, { email: '', messageText: SIGNED }), reply: reply() })
    expect(host.querySelector('.sender-search summary')?.textContent).toBe(
      'Wrong or missing recipient? Search for sender (details found in their message)',
    )
    expect(field(host, 'Name').value).toBe('Sam Example')
    expect(field(host, 'Email').value).toBe('sam.direct@globex.example')
    expect(field(host, 'Phone').value).toBe('801-555-0199')
    expect(field(host, 'LinkedIn profile URL').value).toBe('https://www.linkedin.com/in/sam-example-0199')
    const save = button(host, 'Save contact')
    expect(scheme(save)).toBe('leadstatus:')
    expect(Object.fromEntries(params(save))).toEqual({
      key: KEY,
      contact_name: 'Sam Example',
      contact_email: 'sam.direct@globex.example',
      contact_phone: '801-555-0199',
      contact_linkedin: 'https://www.linkedin.com/in/sam-example-0199',
      contact_role: 'recruiter',
    })
  })

  it('does not repeat an email or phone the lead already has', async () => {
    const host = await form({
      message: target({}, { phone: PHONE, messageText: 'Sam Example, sam.direct@globex.example, 801-555-0199' }),
      reply: reply(),
    })
    expect(field(host, 'Email').value).toBe('')
    expect(field(host, 'Phone').value).toBe('')
    expect(host.querySelector('.sender-search summary')?.textContent).toBe(
      'Wrong or missing recipient? Search for sender',
    )
    const save = button(host, 'Save contact')
    expect(save.tagName).toBe('SPAN')
    expect(save.className).toContain('disabled')
    expect(save.title).toBe('Enter an email, LinkedIn URL, or phone first')
  })

  it('saves what was typed with the chosen role, tells the card, and un-ticks on the next edit', async () => {
    const onApplied = vi.fn()
    const host = await form({ message: target(), reply: reply(), onApplied })
    await type(field(host, 'Name'), 'Robin Example')
    await type(field(host, 'LinkedIn profile URL'), ' https://www.linkedin.com/in/robin-example ')
    await choose(field<HTMLSelectElement>(host, 'This is'), 'hiring_manager')
    expect(optionLabels(field<HTMLSelectElement>(host, 'This is'))).toEqual([
      'Recruiter',
      'Company (careers / HR)',
      'Hiring manager',
    ])
    const save = button(host, 'Save contact')
    expect(Object.fromEntries(params(save))).toEqual({
      key: KEY,
      contact_name: 'Robin Example',
      contact_linkedin: 'https://www.linkedin.com/in/robin-example',
      contact_role: 'hiring_manager',
    })
    await click(save)
    expect(onApplied).toHaveBeenCalledTimes(1)
    expect(button(host, 'Saved ✓').className).toContain('muted')
    await type(field(host, 'Phone'), '801-555-0177')
    expect(params(button(host, 'Save contact')).get('contact_phone')).toBe('801-555-0177')
    await type(field(host, 'Email'), 'robin@globex.example')
    expect(params(button(host, 'Save contact')).get('contact_email')).toBe('robin@globex.example')
  })
})
