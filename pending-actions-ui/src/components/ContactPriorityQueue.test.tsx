import type { ComponentProps } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ContactPriorityQueue } from './ContactPriorityQueue'
import type { LeadSender } from './ManageLeadStatus'
import { DeclineReasonsContext } from '../lib/declineReasons'
import type { ReplyPlan } from '../lib/links'
import {
  buildContactPriorityQueue,
  type ContactPriorityItem,
  type GlobalSearchResult,
} from '../priorityQueue'
import {
  button,
  choose,
  cleanup,
  click,
  findButton,
  flush,
  jsonResponse,
  mount,
  OFFICE_URL,
  SERVER_URL,
  setPageUrl,
  type,
} from '../testing/dom'
import {
  archivedLead,
  clarifyItem,
  decideLead,
  payload,
  replyPlan,
  sendResumeItem,
  THREAD_URL,
  waitItem,
} from '../testing/fixtures'
import { scrollToIndex } from '../testing/virtual'
import type { ClarifyItem, DeclineReason, SendResumeItem, WaitItem } from '../types'

vi.mock('@tanstack/react-virtual', async () => await import('../testing/virtual'))

type QueueProps = ComponentProps<typeof ContactPriorityQueue>

const ACME_KEY = 'acme::data engineer'
const GLOBEX_KEY = 'globex::ml engineer'
const INITECH_KEY = 'initech::platform engineer'
const MESSAGE_ID = 'imap:INBOX:4242'

const PITCH = 'Hello, are you open to a contract Data Engineer role?'
const DRAFT = 'Hi Pat,\n\nHappy to talk this week.'
const DRAFT_SAM = 'Hi Sam,\n\nThe résumé and cover letter are attached.'
const FOLLOWUP = 'Hi Lee,\n\nChecking in on the Platform Engineer role.'
const NO_DRAFT_HINT = 'No generated draft — write your reply here, or paste what you sent.'

const REASONS: DeclineReason[] = [
  { code: 'location', label: 'Not remote', sentence: 'I am only looking at remote roles.' },
  { code: 'other', label: 'Other', sentence: '' },
]

function recipient(over: Partial<ReplyPlan['recipient']> = {}): ReplyPlan['recipient'] {
  return { name: 'Pat Example', email: '', phone: '', threadUrl: '', linkedinUrl: '', via: '', ...over }
}

const LINKEDIN_PLAN = replyPlan({
  channel: 'linkedin',
  recipient: recipient({ threadUrl: THREAD_URL }),
  subject: 'RE: Acme Data Engineer',
  routes: [{ kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true }],
})

const PAT_EMAIL_PLAN = replyPlan({
  recipient: recipient({ email: 'pat@acme.example' }),
  subject: 'RE: Acme Data Engineer',
  routes: [{ kind: 'compose', channel: 'email', to: 'pat@acme.example' }],
})

const LEE_EMAIL_PLAN = replyPlan({
  recipient: recipient({ name: 'Lee Example', email: 'lee@initech.example' }),
  subject: 'RE: Initech Platform Engineer',
  routes: [{ kind: 'compose', channel: 'email', to: 'lee@initech.example' }],
})

function clarify(over: Partial<ClarifyItem> = {}): ContactPriorityItem[] {
  return buildContactPriorityQueue(payload({ clarify: [clarifyItem(over)] }))
}

function send(over: Partial<SendResumeItem> = {}): ContactPriorityItem[] {
  return buildContactPriorityQueue(payload({ sendResume: [sendResumeItem(over)] }))
}

function wait(over: Partial<WaitItem> = {}): ContactPriorityItem[] {
  return buildContactPriorityQueue(payload({ waitSchedule: [waitItem(over)] }))
}

/** A LinkedIn pitch that matched no lead: no key, no company, only the message. */
function unmatched(over: Partial<ClarifyItem> = {}): ContactPriorityItem[] {
  return clarify({
    kind: 'unmatched',
    normalizedKey: undefined,
    company: '',
    title: '',
    subject: 'Contract role',
    messageId: MESSAGE_ID,
    messageBody: PITCH,
    draftReply: DRAFT,
    replyPlan: LINKEDIN_PLAN,
    ...over,
  })
}

function queue(items: ContactPriorityItem[], props: Partial<QueueProps> = {}) {
  return (
    <DeclineReasonsContext.Provider value={props.declineReasons ?? []}>
      <ContactPriorityQueue items={items} filterLabel="All contact" {...props} />
    </DeclineReasonsContext.Provider>
  )
}

async function show(items: ContactPriorityItem[], props: Partial<QueueProps> = {}) {
  return mount(queue(items, props))
}

function rows(host: Element): HTMLLIElement[] {
  return [...host.querySelectorAll<HTMLLIElement>('li.priority-row-slot')]
}

/** The row whose heading (company, title or name) contains `text`. */
function row(host: Element, text: string): HTMLLIElement {
  const found = rows(host).find((r) => r.querySelector('.priority-lead')?.textContent?.includes(text))
  if (!found) throw new Error(`no row for ${text}`)
  return found
}

function leadText(r: Element): string {
  return r.querySelector('.priority-lead')?.textContent ?? ''
}

function chips(r: Element): string[] {
  return [...r.querySelectorAll('.stage-chip, .pkg-chip')].map((c) => c.textContent ?? '')
}

function card(r: Element): HTMLElement {
  return r.querySelector<HTMLElement>('.priority-row')!
}

/** Labels of the row's buttons, left to right. */
function actions(r: Element): string[] {
  return [...r.querySelector('.priority-actions')!.children].map((c) => c.textContent?.trim() ?? '')
}

function meta(r: Element): string[] {
  return [...r.querySelector('.priority-meta')!.children].map((c) => c.textContent ?? '')
}

function nextAction(r: Element): string {
  return r.querySelector('.next-action')?.textContent ?? ''
}

/** The row's state-driven primary button (Reply / Apply / Follow up). */
function primary(r: ParentNode): HTMLButtonElement {
  const found = r.querySelector<HTMLButtonElement>('.priority-actions button[data-primary]')
  if (!found) throw new Error('no primary button')
  return found
}

/** The button that opens the Manage panel: the primary Reply / Follow up, else Manage lead. */
function manage(r: Element): HTMLButtonElement {
  const buttons = [...r.querySelectorAll<HTMLButtonElement>('.priority-actions button')]
  const found =
    buttons.find((b) => /^Manage lead [▾▲]$/.test(b.textContent ?? '')) ??
    buttons.find((b) => b.hasAttribute('data-primary') && /^(Reply|Follow up) [▾▲]$/.test(b.textContent ?? ''))
  if (!found) throw new Error('no Manage lead button')
  return found
}

function panel(r: Element): HTMLElement | null {
  return r.querySelector<HTMLElement>('.lead-panel')
}

function detail(r: Element): HTMLElement | null {
  return r.querySelector<HTMLElement>('.priority-detail')
}

function replyBox(root: Element): HTMLTextAreaElement | null {
  return root.querySelector<HTMLTextAreaElement>('textarea.followup-edit')
}

function searchBox(host: Element): HTMLInputElement {
  return host.querySelector<HTMLInputElement>('input.archive-search')!
}

function href(el: Element | null | undefined): string | null {
  return el?.getAttribute('href') ?? null
}

/** Copy message, past the quality check when it has suggestions. */
async function copyMessage(root: Element) {
  await click(button(root, 'Copy message'))
  const anyway = findButton(root, 'Copy anyway')
  if (anyway) await click(anyway)
}

interface Posted {
  url: string
  body: Record<string, string>
}

/** Fake the page's own API: records every post and answers `answer`. */
function stubLogApi(answer: { ok: boolean; error?: string } = { ok: true }): Posted[] {
  const posted: Posted[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      posted.push({ url, body: JSON.parse(String(init?.body ?? '{}')) as Record<string, string> })
      return jsonResponse(answer, answer.ok)
    }),
  )
  return posted
}

/** hrefs of links whose click the page let through, so the browser would follow them. */
let followed: string[] = []
function catchNavigation(event: Event) {
  const link = event.target instanceof Element ? event.target.closest('a') : null
  if (link && !event.defaultPrevented) followed.push(link.getAttribute('href') || '')
  // happy-dom would otherwise open the link's address.
  event.preventDefault()
}

const writeText = vi.fn(async (_text: string) => {})
const scrollTo = vi.fn()

beforeEach(() => {
  setPageUrl(OFFICE_URL)
  followed = []
  document.addEventListener('click', catchNavigation)
  document.execCommand = () => true
  vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
  vi.spyOn(Element.prototype, 'scrollTo').mockImplementation(scrollTo)
  // Anything that reaches the network without a stub of its own is a test bug.
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      throw new Error(`unexpected fetch of ${url}`)
    }),
  )
})

afterEach(() => {
  document.removeEventListener('click', catchNavigation)
  cleanup()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('ContactPriorityQueue list', () => {
  it('numbers the rows in the order given, with lead, stage, status, score and age', async () => {
    const items = buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem({ status: 'new' })],
        sendResume: [sendResumeItem({ matchPct: 82, status: 'package_generated' })],
        waitSchedule: [waitItem()],
        decideApply: { readyToApply: [decideLead({ verdict: 'pursue', matchPct: 91 })] },
        archivedLeads: [archivedLead({ decidedAt: '2026-11-01T12:00:00+00:00' })],
      }),
    )
    const { host } = await show(items)
    expect(rows(host).map(leadText)).toEqual(items.map((i) => `${i.company} — ${i.title}`))
    expect(rows(host).map((r) => r.querySelector('.priority-rank')?.textContent)).toEqual(['1', '2', '3', '4', '5'])
    expect(rows(host)[0].querySelector('.priority-rank')?.getAttribute('aria-label')).toBe('Priority 1')

    expect(chips(row(host, 'Acme'))).toEqual(['Clarify', 'New'])
    expect(chips(row(host, 'Globex'))).toEqual([
      'Send résumé',
      'Package generated',
      '82% match',
      'Package missing — generate first',
    ])
    expect(chips(row(host, 'Initech'))).toEqual(['Wait / schedule'])
    expect(chips(row(host, 'Hooli'))).toEqual(['Ready to apply', '91% match', 'pursue'])
    expect(chips(row(host, 'Umbrella'))).toEqual(['Closed', 'Closed - skipped'])

    expect(meta(row(host, 'Acme'))).toEqual(['Pat Example', '1× human contact · 2d'])
    expect(meta(row(host, 'Initech'))).toEqual(['Lee Example', '2× human contact · 9d · waiting 6d'])
    expect(meta(row(host, 'Hooli'))).toEqual(['1d'])
    expect(meta(row(host, 'Umbrella'))).toHaveLength(1)
    expect(meta(row(host, 'Umbrella'))[0]).toMatch(/^30d · decided .*2026.* · 2 messages$/)
  })

  it('gives each kind of row its own buttons', async () => {
    const items = buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem()],
        sendResume: [sendResumeItem()],
        waitSchedule: [waitItem()],
        decideApply: { needsDecision: [decideLead({ applyUrl: 'https://jobs.hooli.example/apply/123' })] },
        archivedLeads: [archivedLead()],
      }),
    )
    const { host } = await show(items)
    expect(actions(row(host, 'Acme'))).toEqual(['Reply ▾', 'History', 'Manage lead ▾'])
    expect(actions(row(host, 'Globex'))).toEqual(['Apply ▾', 'History', 'Manage lead ▾'])
    expect(actions(row(host, 'Initech'))).toEqual(['No send — waiting', 'History', 'Manage lead ▾'])
    expect(actions(row(host, 'Hooli'))).toEqual(['History', 'Job posting ↗', 'Manage lead ▾'])
    expect(actions(row(host, 'Umbrella'))).toEqual(['History', 'Manage lead ▾'])

    const apply = findButton(row(host, 'Hooli'), 'Job posting ↗')!
    expect(href(apply)).toBe('https://jobs.hooli.example/apply/123')
    expect(apply.getAttribute('target')).toBe('_blank')
    expect(href(findButton(row(host, 'Acme'), 'History'))).toBe('/api/view-comms?company=Acme&title=Data%20Engineer&key=acme%3A%3Adata%20engineer')
  })

  it('says what to do next: the lead\'s own instruction, else its hint, else a pointer to the buttons', async () => {
    const items = buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem({ nextAction: 'Reply to Pat about the rate.', actionHint: 'not shown' })],
        sendResume: [sendResumeItem({ actionHint: 'Send the package to Sam.' })],
        waitSchedule: [waitItem()],
        archivedLeads: [archivedLead()],
      }),
    )
    const { host } = await show(items)
    expect(nextAction(row(host, 'Acme'))).toBe('Next: Reply to Pat about the rate.')
    expect(nextAction(row(host, 'Globex'))).toBe('Next: Send the package to Sam.')
    expect(nextAction(row(host, 'Initech'))).toBe('Next: See the stage chip and use the buttons on the right.')
    expect(nextAction(row(host, 'Umbrella'))).toBe(
      'Next: Closed — browse history or update status if this should still be active.',
    )
  })

  it('makes each tracked lead\'s row a link target and leaves unmatched pitches without one', async () => {
    const { host } = await show([...clarify(), ...unmatched()])
    const acme = row(host, 'Acme')
    expect(acme.id).toBe('lead-acme--data-engineer')
    expect(acme.dataset.leadKey).toBe(ACME_KEY)
    const pitch = row(host, 'Contract role')
    expect(pitch.id).toBe('')
    expect(pitch.dataset.leadKey).toBeUndefined()
  })

  it('says the slice is clear when there are no leads in it', async () => {
    const { host } = await show([], { filterLabel: 'Send résumé' })
    expect(host.querySelector('.empty-hint')?.textContent).toBe(
      "No matching leads in send résumé — change Section or Status, or you're clear on this slice.",
    )
    expect(rows(host)).toHaveLength(0)
    expect(scrollTo).not.toHaveBeenCalled()
  })

  it('heads each section once when the list is in priority order', async () => {
    const items = buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem({ todayTier: 1, todayLabel: 'Reply to recruiter', todayRank: 1 })],
        sendResume: [sendResumeItem({ todayTier: 1, todayLabel: 'Reply to recruiter', todayRank: 2 })],
        waitSchedule: [waitItem({ todayTier: 3, todayLabel: 'Follow up', todayRank: 3 })],
        archivedLeads: [archivedLead()],
      }),
    )
    const view = await show(items, { showTierHeadings: true })
    const headings = [...view.host.querySelectorAll('.today-tier-heading')]
    expect(headings.map((h) => h.textContent)).toEqual(['Reply to recruiter', 'Follow up'])
    expect(headings.map((h) => h.className)).toEqual([
      'today-tier-heading today-tier-1',
      'today-tier-heading today-tier-3',
    ])
    expect(row(view.host, 'Acme').querySelector('.today-tier-heading')?.textContent).toBe('Reply to recruiter')
    expect(row(view.host, 'Globex').querySelector('.today-tier-heading')).toBeNull()
    expect(row(view.host, 'Umbrella').querySelector('.today-tier-heading')).toBeNull()

    await view.rerender(queue(items, { showTierHeadings: false }))
    expect(view.host.querySelectorAll('.today-tier-heading')).toHaveLength(0)
  })
})

describe('ContactPriorityQueue lead heading', () => {
  it('links company and title to their folders on the office share', async () => {
    const { host } = await show(clarify({ companyFolderPath: 'Acme', folderPath: 'Acme/Data Engineer' }))
    const company = host.querySelector<HTMLAnchorElement>('a.company-link')!
    const title = host.querySelector<HTMLAnchorElement>('a.title-link')!
    expect(company.textContent).toBe('Acme')
    expect(href(company)).toBe('smb://mini1.local/Resumes/2026/Acme')
    expect(company.title).toBe('Open company folder in Finder')
    expect(title.textContent).toBe('Data Engineer')
    expect(href(title)).toBe('smb://mini1.local/Resumes/2026/Acme/Data%20Engineer')
    expect(title.title).toBe("Open this role's folder in Finder")
    expect(leadText(rows(host)[0])).toBe('Acme — Data Engineer')
  })

  it('uses the Finder helper for those folders when the browser is on the server Mac', async () => {
    setPageUrl(SERVER_URL)
    const { host } = await show(clarify({ companyFolderPath: 'Acme', folderPath: 'Acme/Data Engineer' }))
    expect(href(host.querySelector('a.company-link'))).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Acme')}`,
    )
    expect(href(host.querySelector('a.title-link'))).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Acme/Data Engineer')}`,
    )
  })

  it('shows plain text when the lead has no folder the page can open', async () => {
    const { host } = await show(clarify({ companyFolderPath: '/tmp/elsewhere', folderPath: undefined }))
    expect(host.querySelector('a.company-link')).toBeNull()
    expect(host.querySelector('a.title-link')).toBeNull()
    expect(leadText(rows(host)[0])).toBe('Acme — Data Engineer')
  })

  it('shows only the part it has, and keeps History in place but disabled when either is missing', async () => {
    const historyControl = (r: Element) =>
      [...r.querySelector('.priority-actions')!.children].find((c) => c.textContent === 'History')!
    const view = await show(clarify({ title: '', subject: '' }))
    expect(leadText(rows(view.host)[0])).toBe('Acme')
    expect(actions(rows(view.host)[0])).toEqual(['Reply ▾', 'History', 'Manage lead ▾'])
    expect(historyControl(rows(view.host)[0]).className).toBe('btn disabled')

    await view.rerender(queue(clarify({ company: '' })))
    expect(leadText(rows(view.host)[0])).toBe('Data Engineer')
    expect(historyControl(rows(view.host)[0]).tagName).toBe('SPAN')
  })

  it('calls a company_TBD placeholder "Unknown company"', async () => {
    const { host } = await show(clarify({ company: 'company_TBD' }))
    expect(leadText(rows(host)[0])).toBe('Unknown company — Data Engineer')
  })

  it('falls back to the recruiter\'s name, then to "(unnamed lead)"', async () => {
    const view = await show(clarify({ company: '', title: '', subject: '' }))
    expect(leadText(rows(view.host)[0])).toBe('Pat Example')

    await view.rerender(queue(clarify({ company: '', title: '', subject: '', recruiterName: '' })))
    expect(leadText(rows(view.host)[0])).toBe('(unnamed lead)')
    expect(meta(rows(view.host)[0])).toEqual(['1× human contact · 2d'])
  })

  it('shows the recruiter\'s phone as a call link and the plan\'s email', async () => {
    const { host } = await show(clarify({ recruiterPhone: '801-555-0142 (mobile)', replyPlan: PAT_EMAIL_PLAN }))
    const phone = host.querySelector<HTMLAnchorElement>('a.phone-link')!
    expect(phone.textContent).toBe('801-555-0142 (mobile)')
    expect(href(phone)).toBe('tel:8015550142')
    expect(meta(rows(host)[0])).toEqual([
      'Pat Example',
      '801-555-0142 (mobile)',
      'Email · pat@acme.example',
      '1× human contact · 2d',
    ])
  })

  it('shows a phone it cannot dial as plain text', async () => {
    const { host } = await show(clarify({ recruiterPhone: 'ext. 12' }))
    expect(host.querySelector('a.phone-link')).toBeNull()
    expect(meta(rows(host)[0])).toEqual(['Pat Example', 'ext. 12', '1× human contact · 2d'])
  })
})

describe('ContactPriorityQueue chips', () => {
  it('names each Decide/apply bucket', async () => {
    const lead = (company: string) => decideLead({ company, normalizedKey: `${company.toLowerCase()}::staff engineer` })
    const { host } = await show(
      buildContactPriorityQueue(
        payload({
          decideApply: {
            readyToApply: [lead('Aaa')],
            needsDecision: [lead('Bbb')],
            needsDecisionForced: [lead('Ccc')],
            awaitingLlmReview: [lead('Ddd')],
            jdUnresolved: [lead('Eee')],
          },
        }),
      ),
    )
    expect(['Aaa', 'Bbb', 'Ccc', 'Ddd', 'Eee'].map((c) => chips(row(host, c))[0])).toEqual([
      'Ready to apply',
      'Needs decision',
      'Forced review',
      'Awaiting LLM',
      'JD unresolved',
    ])
  })

  it('falls back to the stage name for a bucket it does not know, and to the raw stage for an unknown stage', async () => {
    const [lead] = buildContactPriorityQueue(payload({ decideApply: { readyToApply: [decideLead()] } }))
    const view = await show([{ ...lead, decideBucket: 'brandNew' as ContactPriorityItem['decideBucket'] }])
    expect(chips(rows(view.host)[0])[0]).toBe('Decide / apply')

    await view.rerender(
      queue([{ ...lead, decideBucket: undefined, stage: 'on_hold' as ContactPriorityItem['stage'] }]),
    )
    expect(chips(rows(view.host)[0])[0]).toBe('on_hold')
  })

  it('flags a recruiter who is waiting, has replied, or wrote on a low match', async () => {
    const view = await show(clarify({ replyDue: true, theirReply: true, unansweredDays: 3, lowMatch: true }))
    expect(chips(rows(view.host)[0])).toEqual([
      'Clarify',
      'Replied to you',
      'Recruiter waiting on you · 3d',
      'Low match',
    ])
    expect(card(rows(view.host)[0]).className).toBe('priority-row reply-due their-reply')

    await view.rerender(queue(clarify({ replyDue: true })))
    expect(chips(rows(view.host)[0])).toEqual(['Clarify', 'Recruiter waiting on you'])
  })

  it('marks a due follow-up with how long it has waited against the threshold', async () => {
    const view = await show(wait({ followUpDue: true }))
    expect(chips(rows(view.host)[0])).toEqual(['Wait / schedule', 'Follow-up due (6d ≥ 7d)'])
    expect(card(rows(view.host)[0]).className).toBe('priority-row follow-up-due')
    expect(actions(rows(view.host)[0])).not.toContain('No send — waiting')

    await view.rerender(queue(wait({ followUpDue: true, followUpThresholdDays: 5 })))
    expect(chips(rows(view.host)[0])).toContain('Follow-up due (6d ≥ 5d)')
  })

  it('greys a probably-dead lead instead of marking its follow-up due', async () => {
    const { host } = await show(wait({ followUpDue: true, todayTier: 9 }))
    expect(card(rows(host)[0]).className).toBe('priority-row probably-dead')
  })

  it('shows why a lead was declined and offers Reopen when the recruiter answers the decline', async () => {
    const view = await show(
      clarify({ postDecline: true, declineReasonLabel: 'Rate too low', termsChanged: true, status: 'skipped' }),
    )
    expect(chips(rows(view.host)[0])).toEqual([
      'Clarify',
      'Closed - skipped',
      'Declined: Rate too low',
      'Terms may have changed',
    ])
    const reopen = findButton(rows(view.host)[0], 'Reopen')!
    expect(href(reopen)).toBe(
      `leadstatus://set?key=${encodeURIComponent(ACME_KEY)}&status=pursued&reason=${encodeURIComponent(
        'Reopened after recruiter replied to decline',
      )}`,
    )
    expect(reopen.title).toBe('Move this lead back to Pursued so it re-enters the normal flow')

    await view.rerender(queue(clarify({ postDecline: true })))
    expect(chips(rows(view.host)[0])).toEqual(['Clarify', 'Declined: skipped'])
  })

  it('offers Reopen on a skipped lead that got a new message', async () => {
    const { host } = await show(clarify({ afterSkip: true }))
    expect(chips(rows(host)[0])).toEqual(['Clarify', 'Skipped lead — new message'])
    expect(href(findButton(rows(host)[0], 'Reopen'))).toBe(
      `leadstatus://set?key=${encodeURIComponent(ACME_KEY)}&status=pursued&reason=${encodeURIComponent(
        'Reopened after a recruiter wrote on a skipped lead',
      )}`,
    )
  })

  it('has no Reopen on an ordinary lead or on a pitch that matched no lead', async () => {
    const { host } = await show([...clarify(), ...unmatched({ afterSkip: true })])
    expect(findButton(host, 'Reopen')).toBeUndefined()
  })

  it('says the recruiter asked for a résumé on a lead still being decided, not on one already at Send résumé', async () => {
    const items = buildContactPriorityQueue(
      payload({
        sendResume: [sendResumeItem({ resumeRequested: true, packageReady: true })],
        decideApply: { needsDecision: [decideLead({ resumeRequested: true })] },
      }),
    )
    const { host } = await show(items)
    expect(chips(row(host, 'Hooli'))).toEqual(['Needs decision', 'Recruiter asked for résumé'])
    expect(chips(row(host, 'Globex'))).toEqual(['Send résumé', 'Package ready'])
  })

  it('links a duplicate to the lead it was skipped for', async () => {
    const onJumpToSurvivor = vi.fn()
    const items = buildContactPriorityQueue(
      payload({
        archivedLeads: [
          archivedLead({ duplicateOfKey: ACME_KEY, duplicateOfTitle: 'Data Engineer', duplicateOfCompany: 'Acme' }),
        ],
      }),
    )
    const view = await show(items, { onJumpToSurvivor })
    expect(chips(rows(view.host)[0])[0]).toBe('Duplicate')
    const link = view.host.querySelector<HTMLAnchorElement>('a.link-button')!
    expect(link.textContent).toBe('Duplicate of Data Engineer @ Acme')
    expect(href(link)).toBe('#lead-acme--data-engineer')
    await click(link)
    expect(onJumpToSurvivor).toHaveBeenCalledWith(ACME_KEY)
    expect(followed).toEqual([])

    await view.rerender(queue(items))
    expect(view.host.querySelector('a.link-button')).toBeNull()
  })

  it('says "this lead" when the surviving lead\'s name is not known', async () => {
    const items = buildContactPriorityQueue(payload({ archivedLeads: [archivedLead({ duplicateOfKey: ACME_KEY })] }))
    const { host } = await show(items, { onJumpToSurvivor: vi.fn() })
    expect(host.querySelector('a.link-button')?.textContent).toBe('Duplicate of this lead')
  })

  it('counts a lead\'s duplicates and opens them on click', async () => {
    const onViewDuplicates = vi.fn()
    const items = clarify({ duplicateCount: 2, duplicateKeys: ['acme::data engineer ii', 'acme::data engineer iii'] })
    const view = await show(items, { onViewDuplicates })
    const badge = view.host.querySelector<HTMLAnchorElement>('a.dup-badge')!
    expect(badge.textContent).toBe('2 duplicates')
    expect(href(badge)).toBe('#lead-acme--data-engineer-ii')
    await click(badge)
    expect(onViewDuplicates).toHaveBeenCalledWith(ACME_KEY, 'acme::data engineer ii')

    await view.rerender(queue(items))
    expect(view.host.querySelector('a.dup-badge')).toBeNull()
  })

  it('shows the reply channel, linked to the conversation or the last message', async () => {
    const view = await show(clarify({ replyPlan: LINKEDIN_PLAN }))
    let badge = view.host.querySelector('.channel-badge')!
    expect(badge.textContent).toBe('LinkedIn')
    expect(href(badge)).toBe(THREAD_URL)

    const gmailUrl = 'https://mail.google.com/mail/u/0/#all/abc123'
    await view.rerender(queue(clarify({ replyPlan: PAT_EMAIL_PLAN, gmailUrl })))
    badge = view.host.querySelector('.channel-badge')!
    expect(badge.textContent).toBe('Email')
    expect(href(badge)).toBe(gmailUrl)

    await view.rerender(queue(clarify({ replyPlan: PAT_EMAIL_PLAN })))
    badge = view.host.querySelector('.channel-badge')!
    expect(badge.tagName).toBe('SPAN')

    await view.rerender(queue(clarify({ replyPlan: replyPlan({ channel: 'other', routes: [] }) })))
    expect(view.host.querySelector('.channel-badge')).toBeNull()
  })
})

describe('ContactPriorityQueue search', () => {
  function three(): ContactPriorityItem[] {
    return buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem({ recruiterPhone: '(801) 555-0142' })],
        sendResume: [sendResumeItem()],
        waitSchedule: [waitItem()],
      }),
    )
  }

  it('narrows the list by company, title, recruiter, email or phone, and renumbers it', async () => {
    const { host } = await show(three())
    const box = searchBox(host)
    expect(box.placeholder).toBe('Search company, title, recruiter, email, or phone…')

    await type(box, 'globex')
    expect(rows(host).map(leadText)).toEqual(['Globex — ML Engineer'])
    expect(rows(host)[0].querySelector('.priority-rank')?.textContent).toBe('1')

    await type(box, 'platform')
    expect(rows(host).map(leadText)).toEqual(['Initech — Platform Engineer'])
    await type(box, 'pat example')
    expect(rows(host).map(leadText)).toEqual(['Acme — Data Engineer'])
    await type(box, 'sam@globex.example')
    expect(rows(host).map(leadText)).toEqual(['Globex — ML Engineer'])
    await type(box, '801-555-0142')
    expect(rows(host).map(leadText)).toEqual(['Acme — Data Engineer'])
    await type(box, 'acme data')
    expect(rows(host).map(leadText)).toEqual(['Acme — Data Engineer'])

    await type(box, '   ')
    expect(rows(host)).toHaveLength(3)
  })

  it('says so when nothing in the slice matches', async () => {
    const { host } = await show(three(), { filterLabel: 'Active work' })
    await type(searchBox(host), 'zzz')
    expect(rows(host)).toHaveLength(0)
    expect(host.querySelector('.empty-hint')?.textContent).toBe('No active work leads match "zzz".')
  })

  const INDEX: GlobalSearchResult[] = [
    { normalizedKey: ACME_KEY, company: 'Acme', title: 'Data Engineer', tab: 'clarify' },
    { normalizedKey: 'umbrella::data analyst', company: 'Umbrella', title: 'Data Analyst', status: 'skipped', tab: 'archived' },
    { normalizedKey: 'hooli::data lead', company: 'Hooli', title: 'Data Lead', tab: 'decide_apply' },
    { normalizedKey: 'vandelay::importer', company: 'Vandelay', title: 'Importer', status: 'on_hold', tab: 'tier-2' },
  ]

  it('offers matching leads that the current filters hide, and jumps to the one clicked', async () => {
    const onJumpToResult = vi.fn()
    const { host } = await show(three(), { searchIndex: INDEX, onJumpToResult })
    expect(host.querySelector('.global-search-results')).toBeNull()

    await type(searchBox(host), 'data')
    expect(rows(host).map(leadText)).toEqual(['Acme — Data Engineer'])
    const results = host.querySelector('.global-search-results')!
    expect(results.querySelector('.global-search-empty')?.textContent).toBe('2 matches hidden by the current filters')
    const found = [...results.querySelectorAll<HTMLButtonElement>('button.global-search-result')]
    expect(found.map((b) => b.querySelector('.global-search-result-main')?.textContent)).toEqual([
      'Data Analyst @ Umbrella',
      'Data Lead @ Hooli',
    ])
    expect(found.map((b) => b.querySelector('.global-search-result-meta')?.textContent)).toEqual([
      'Closed · Closed - skipped',
      'Decide / apply',
    ])
    await click(found[1])
    expect(onJumpToResult).toHaveBeenCalledTimes(1)
    expect(onJumpToResult).toHaveBeenCalledWith(INDEX[2])
  })

  it('counts a single hidden match in the singular and shows a tab or status it has no name for as-is', async () => {
    const { host } = await show(three(), { searchIndex: INDEX, onJumpToResult: vi.fn() })
    await type(searchBox(host), 'vandelay')
    expect(host.querySelector('.global-search-empty')?.textContent).toBe('1 match hidden by the current filters')
    expect(host.querySelector('.global-search-result-meta')?.textContent).toBe('tier-2 · on_hold')
    expect(host.querySelector('.empty-hint')?.textContent).toBe('No all contact leads match "vandelay".')
  })

  it('offers nothing from other tabs when the page gives it no way to jump there', async () => {
    const { host } = await show(three(), { searchIndex: INDEX })
    await type(searchBox(host), 'data')
    expect(host.querySelector('.global-search-results')).toBeNull()
  })
})

describe('ContactPriorityQueue jump to a lead', () => {
  function three(): ContactPriorityItem[] {
    return buildContactPriorityQueue(
      payload({ clarify: [clarifyItem()], sendResume: [sendResumeItem()], waitSchedule: [waitItem()] }),
    )
  }

  it('scrolls to the highlighted lead and flashes its row', async () => {
    const items = three()
    const { host } = await show(items, { highlightKey: GLOBEX_KEY })
    const at = items.findIndex((i) => i.normalizedKey === GLOBEX_KEY)
    expect(scrollToIndex).toHaveBeenLastCalledWith(at, { align: 'center' })
    expect(scrollTo).not.toHaveBeenCalled()
    expect(card(row(host, 'Globex')).className).toContain('lead-highlight')
    expect(card(row(host, 'Acme')).className).not.toContain('lead-highlight')
  })

  it('drops a search that would hide the lead being jumped to', async () => {
    const items = three()
    const view = await show(items)
    await type(searchBox(view.host), 'acme')
    expect(rows(view.host)).toHaveLength(1)

    await view.rerender(queue(items, { highlightKey: GLOBEX_KEY }))
    expect(searchBox(view.host).value).toBe('')
    expect(rows(view.host)).toHaveLength(3)
    expect(scrollToIndex).toHaveBeenLastCalledWith(
      items.findIndex((i) => i.normalizedKey === GLOBEX_KEY),
      { align: 'center' },
    )
  })

  it('keeps what is typed after the jump when the page data refreshes during the highlight', async () => {
    const view = await show(three(), { highlightKey: GLOBEX_KEY })
    await type(searchBox(view.host), 'acme')
    expect(rows(view.host)).toHaveLength(1)

    // A background refresh hands over a new list while the row is still highlighted.
    await view.rerender(queue(three(), { highlightKey: GLOBEX_KEY }))
    expect(searchBox(view.host).value).toBe('acme')
    expect(rows(view.host)).toHaveLength(1)
  })

  it('still drops the search when the lead being jumped to arrives with a later refresh', async () => {
    const view = await show(three().filter((i) => i.normalizedKey !== GLOBEX_KEY))
    await type(searchBox(view.host), 'acme')

    await view.rerender(
      queue(
        three().filter((i) => i.normalizedKey !== GLOBEX_KEY),
        { highlightKey: GLOBEX_KEY },
      ),
    )
    expect(searchBox(view.host).value).toBe('acme')
    await view.rerender(queue(three(), { highlightKey: GLOBEX_KEY }))
    expect(searchBox(view.host).value).toBe('')

    // A second jump to the same lead, after the highlight ended, clears again.
    await type(searchBox(view.host), 'acme')
    await view.rerender(queue(three()))
    expect(searchBox(view.host).value).toBe('acme')
    await view.rerender(queue(three(), { highlightKey: GLOBEX_KEY }))
    expect(searchBox(view.host).value).toBe('')
  })

  it('keeps the search and starts at the top when the highlighted lead is not in this slice', async () => {
    const items = three()
    const view = await show(items)
    await type(searchBox(view.host), 'acme')
    scrollTo.mockClear()

    await view.rerender(queue(items, { highlightKey: 'umbrella::analyst' }))
    expect(searchBox(view.host).value).toBe('acme')
    expect(scrollToIndex).not.toHaveBeenCalled()
    expect(scrollTo).toHaveBeenCalledWith({ top: 0 })
    expect(view.host.querySelector('.lead-highlight')).toBeNull()
  })

  it('stays on the jumped-to lead when the highlight ends by itself', async () => {
    const items = three()
    const view = await show(items, { highlightKey: GLOBEX_KEY })
    scrollTo.mockClear()
    scrollToIndex.mockClear()

    // App clears highlightKey 4.5s after the jump; nothing else changes.
    await view.rerender(queue(items))
    expect(scrollTo).not.toHaveBeenCalled()
    expect(scrollToIndex).not.toHaveBeenCalled()

    // A later filter change still starts the new slice at the top.
    await view.rerender(queue(items, { filterLabel: 'Clarify' }))
    expect(scrollTo).toHaveBeenCalledWith({ top: 0 })
  })

  it('goes back to the top of the list when the filter or the search changes', async () => {
    const items = three()
    const view = await show(items)
    expect(scrollTo).toHaveBeenCalledTimes(1)
    expect(scrollTo).toHaveBeenLastCalledWith({ top: 0 })
    expect(scrollTo.mock.contexts[0]).toBe(view.host.querySelector('.priority-list-scroll'))

    await view.rerender(queue(items, { filterLabel: 'Clarify' }))
    expect(scrollTo).toHaveBeenCalledTimes(2)

    await type(searchBox(view.host), 'acme')
    expect(scrollTo).toHaveBeenCalledTimes(3)
    expect(scrollToIndex).not.toHaveBeenCalled()
  })
})

describe('ContactPriorityQueue consistent primary action (CARD-22)', () => {
  it('gives every recruiter-waiting card the same first button, with or without a draft or lead record', async () => {
    for (const item of [
      clarify({ draftReply: DRAFT, messageBody: PITCH, replyPlan: LINKEDIN_PLAN }),
      clarify({}),
      unmatched({ replyDue: true, unansweredDays: 3 }),
    ]) {
      const { host } = await show(item)
      const r = rows(host)[0]
      expect(actions(r)[0]).toBe('Reply ▾')
      expect(primary(r).className).toBe('btn primary')
      expect(primary(r).getAttribute('aria-expanded')).toBe('false')
      await click(primary(r))
      expect(primary(rows(host)[0]).textContent).toBe('Reply ▲')
      cleanup()
    }
  })

  it('leads a ready-to-apply lead with Apply ↗ to the posting', async () => {
    const items = buildContactPriorityQueue(
      payload({ decideApply: { readyToApply: [decideLead({ applyUrl: 'https://jobs.hooli.example/apply/123' })] } }),
    )
    const { host } = await show(items)
    const r = row(host, 'Hooli')
    expect(actions(r)).toEqual(['Apply ↗', 'History', 'Manage lead ▾'])
    expect(href(findButton(r, 'Apply ↗'))).toBe('https://jobs.hooli.example/apply/123')
  })

  it('drops a YOUR ACTION: prefix so every card reads "Next: …"', async () => {
    const { host } = await show(clarify({ nextAction: 'YOUR ACTION: Package is ready — submit it.' }))
    expect(nextAction(rows(host)[0])).toBe('Next: Package is ready — submit it.')
  })
})

describe('ContactPriorityQueue Request JD (2026-12-18)', () => {
  it('leads a JD-unresolved card that has a draft with Request JD, opening the reply panel on it', async () => {
    const items = buildContactPriorityQueue(
      payload({
        decideApply: {
          jdUnresolved: [decideLead({ recruiterName: 'Molly Tyle', draftReply: 'Hi Molly,\n\nCould you send the full job description?' })],
        },
      }),
    )
    const { host } = await show(items)
    const r = rows(host)[0]
    expect(actions(r)[0]).toBe('Request JD ▾')
    expect(r.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: No full job description yet — ask Molly Tyle for it',
    )
    await click(primary(r))
    expect(replyBox(panel(rows(host)[0])!)!.value).toBe('Hi Molly,\n\nCould you send the full job description?')
  })

  it('keeps a JD-unresolved card without a draft on Manage lead', async () => {
    const items = buildContactPriorityQueue(payload({ decideApply: { jdUnresolved: [decideLead()] } }))
    const { host } = await show(items)
    expect(actions(rows(host)[0])).not.toContain('Request JD ▾')
  })
})

describe('ContactPriorityQueue current status line', () => {
  it('says the recruiter is waiting and where the reply goes, with Open reply as step 1', async () => {
    const { host } = await show(clarify({ draftReply: DRAFT, messageBody: PITCH, replyPlan: LINKEDIN_PLAN }))
    const r = rows(host)[0]
    expect(r.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: Pat Example is waiting on you (2d)',
    )
    expect(r.querySelector('.next-action-sendto')?.textContent).toBe('Send to: Pat Example · LinkedIn thread')
    expect(manage(r).className).toBe('btn primary')
    expect(manage(r).querySelector('.step-badge')).toBeNull()
    expect(actions(r)).toEqual(['Reply ▾', 'History'])
  })

  it('counts the days from the unanswered message when it knows them', async () => {
    const { host } = await show(clarify({ draftReply: DRAFT, replyPlan: LINKEDIN_PLAN, unansweredDays: 5 }))
    expect(host.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: Pat Example is waiting on you (5d)',
    )
  })

  it('names the address or number for an email or text route', async () => {
    const view = await show(clarify({ draftReply: DRAFT, replyPlan: PAT_EMAIL_PLAN }))
    expect(view.host.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: Pat Example · email pat@acme.example',
    )

    const textPlan = replyPlan({
      channel: 'sms',
      recipient: recipient({ phone: '801-555-0142' }),
      routes: [{ kind: 'text', channel: 'other', to: '801-555-0142' }],
    })
    await view.rerender(queue(clarify({ draftReply: DRAFT, replyPlan: textPlan })))
    expect(view.host.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: Pat Example · text 801-555-0142',
    )
  })

  it('says where an address came from when it was found on another record', async () => {
    const { host } = await show(
      clarify({
        draftReply: DRAFT,
        replyPlan: PAT_EMAIL_PLAN,
        resolvedEmail: 'pat@acme.example',
        resolvedVia: 'another Acme lead',
      }),
    )
    expect(host.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: Pat Example · email pat@acme.example (found via another Acme lead)',
    )
  })

  it('says there is nothing on file when the lead has no route', async () => {
    const view = await show(clarify({ draftReply: DRAFT }))
    expect(view.host.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: Pat Example — no email, LinkedIn or phone on file',
    )

    await view.rerender(queue(clarify({ draftReply: DRAFT, recruiterName: '' })))
    expect(view.host.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: The recruiter is waiting on you (2d)',
    )
    expect(view.host.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: The recruiter — no email, LinkedIn or phone on file',
    )
  })

  it('says a follow-up is due and offers Open follow-up as step 1', async () => {
    const { host } = await show(wait({ followUpDue: true, followupDraft: FOLLOWUP, replyPlan: LEE_EMAIL_PLAN }))
    const r = rows(host)[0]
    expect(r.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: No reply from Lee Example in 6d — time to follow up',
    )
    expect(r.querySelector('.next-action-sendto')?.textContent).toBe(
      'Send to: Lee Example · email lee@initech.example',
    )
    expect(actions(r)).toEqual(['Follow up ▾', 'History'])
  })

  it('words the follow-up line for a recruiter with no name or an unknown wait', async () => {
    const [item] = wait({ followUpDue: true, followupDraft: FOLLOWUP, replyPlan: LEE_EMAIL_PLAN, recruiterName: '' })
    const view = await show([item])
    expect(view.host.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: No reply from the recruiter in 6d — time to follow up',
    )

    await view.rerender(queue([{ ...item, recruiterName: 'Lee Example', waitingDays: undefined }]))
    expect(view.host.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: No reply from Lee Example in ?d — time to follow up',
    )
  })

  it.each([
    ['stale', { staleActive: true }],
    ['reopened', { reopened: true }],
    ['without a follow-up draft', { followupDraft: undefined }],
  ] satisfies [string, Partial<WaitItem>][])(
    'leaves a due follow-up as an ordinary Manage lead row when the lead is %s',
    async (_why, over) => {
      const { host } = await show(
        wait({
          followUpDue: true,
          followupDraft: FOLLOWUP,
          replyPlan: LEE_EMAIL_PLAN,
          nextAction: 'Decide whether to keep chasing.',
          ...over,
        }),
      )
      const r = rows(host)[0]
      expect(r.querySelector('.next-action-status')).toBeNull()
      expect(nextAction(r)).toBe('Next: Decide whether to keep chasing.')
      expect(actions(r)).toEqual(['History', 'Manage lead ▾'])
      expect(manage(r).className).toBe('btn link muted')
    },
  )

  it('says a recruiter is waiting on an unmatched LinkedIn pitch, with no Send to line or Manage lead', async () => {
    const { host } = await show(unmatched({ replyDue: true, unansweredDays: 3 }))
    const r = rows(host)[0]
    expect(r.querySelector('.next-action-status')?.textContent).toBe(
      'Current status: Pat Example is waiting on you (3d)',
    )
    expect(r.querySelector('.next-action-sendto')).toBeNull()
    expect(actions(r)).toEqual(['Reply ▾', 'History'])
  })

  it('shows the plain next action for an unmatched email pitch, which is answered by a Sent-folder scan', async () => {
    const { host } = await show(
      unmatched({ channel: 'email', replyDue: true, nextAction: 'Reply to the email.', replyPlan: PAT_EMAIL_PLAN }),
    )
    expect(host.querySelector('.next-action-status')).toBeNull()
    expect(nextAction(rows(host)[0])).toBe('Next: Reply to the email.')
  })
})

describe('ContactPriorityQueue Manage lead', () => {
  it('opens under its row, one lead at a time, and closes on a second click', async () => {
    const items = buildContactPriorityQueue(payload({ clarify: [clarifyItem({ status: 'new' })], waitSchedule: [waitItem()] }))
    const { host } = await show(items)
    expect(host.querySelector('.lead-panel')).toBeNull()

    await click(manage(row(host, 'Acme')))
    expect(panel(row(host, 'Acme'))?.querySelector('.lead-panel-title')?.textContent).toBe('Manage Lead')
    expect(panel(row(host, 'Acme'))?.querySelector('.manage-lead-current')?.textContent).toBe('Current status: New')
    expect(manage(row(host, 'Acme')).textContent).toBe('Manage lead ▲')

    await click(manage(row(host, 'Initech')))
    expect(panel(row(host, 'Acme'))).toBeNull()
    expect(panel(row(host, 'Initech'))).not.toBeNull()
    expect(manage(row(host, 'Acme')).textContent).toBe('Manage lead ▾')
    expect(host.querySelectorAll('.lead-panel')).toHaveLength(1)

    await click(manage(row(host, 'Initech')))
    expect(host.querySelector('.lead-panel')).toBeNull()
  })

  it('closes on Cancel', async () => {
    const { host } = await show(clarify())
    await click(manage(rows(host)[0]))
    await click(button(panel(rows(host)[0])!, 'Cancel'))
    expect(host.querySelector('.lead-panel')).toBeNull()
    expect(manage(rows(host)[0]).textContent).toBe('Manage lead ▾')
  })

  it.each([
    ['skipped', true],
    ['rejected', true],
    ['deleted', true],
    ['unavailable', true],
    ['hired', true],
    ['applied', false],
    ['interviewing', false],
  ])('applies "%s" through the lead-status helper and reports whether the row should go (%s)', async (status, hide) => {
    const onLeadActioned = vi.fn()
    const { host } = await show(clarify({ status: 'new' }), { onLeadActioned })
    await click(manage(rows(host)[0]))
    const form = panel(rows(host)[0])!
    await choose(form.querySelector<HTMLSelectElement>('.manage-lead-action select')!, status)
    const apply = button(form, 'Save')
    expect(href(apply)).toBe(`leadstatus://set?key=${encodeURIComponent(ACME_KEY)}&status=${status}`)
    await click(apply)
    expect(onLeadActioned).toHaveBeenCalledTimes(1)
    expect(onLeadActioned).toHaveBeenCalledWith(ACME_KEY, hide)
    expect(followed).toEqual([`leadstatus://set?key=${encodeURIComponent(ACME_KEY)}&status=${status}`])
    expect(findButton(form, 'Saved ✓')).toBeDefined()
  })

  it('opens a waiting recruiter\'s card on the reply, with their message, and logs exactly what was sent', async () => {
    const posted = stubLogApi()
    const onLeadActioned = vi.fn()
    const { host } = await show(
      clarify({ status: 'pursued', draftReply: DRAFT, messageBody: PITCH, replyPlan: LINKEDIN_PLAN }),
      { onLeadActioned },
    )
    await click(manage(rows(host)[0]))
    expect(manage(rows(host)[0]).textContent).toBe('Reply ▲')
    const form = panel(rows(host)[0])!
    expect(form.querySelector<HTMLSelectElement>('.manage-lead-action select')!.value).toBe('__reply__')
    expect(replyBox(form)!.value).toBe(DRAFT)
    const received = form.querySelector('details.original-message')!
    expect(received.querySelector('summary')?.textContent).toBe('Pat Example')
    expect(received.querySelector('pre')?.textContent).toBe(PITCH)

    const edited = `${DRAFT}\n\nTuesday works.`
    await type(replyBox(form)!, edited)
    await click(button(form, 'Message sent?'))
    expect(posted).toEqual([
      {
        url: '/api/message-sent',
        body: { scheme: 'leadstatus', key: ACME_KEY, status: 'pursued', sent_channel: 'linkedin', sent_message: edited },
      },
    ])
    expect(onLeadActioned).toHaveBeenCalledWith(ACME_KEY, true)
  })

  it('opens a due follow-up on the follow-up message and keeps the row after it is logged', async () => {
    const posted = stubLogApi()
    const onLeadActioned = vi.fn()
    const { host } = await show(
      wait({ status: 'applied', followUpDue: true, followupDraft: FOLLOWUP, replyPlan: LEE_EMAIL_PLAN }),
      { onLeadActioned },
    )
    await click(manage(rows(host)[0]))
    const form = panel(rows(host)[0])!
    expect(form.querySelector<HTMLSelectElement>('.manage-lead-action select')!.value).toBe('following_up')
    expect(replyBox(form)!.value).toBe(FOLLOWUP)

    await click(button(form, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      { scheme: 'leadstatus', key: INITECH_KEY, status: 'following_up', sent_channel: 'email', sent_message: FOLLOWUP },
    ])
    expect(onLeadActioned).toHaveBeenCalledWith(`wait:${INITECH_KEY}`, false)
  })

  it('opens a Send résumé lead on its drafted message, with the package buttons when the package is on disk', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(
      send({ draftReply: DRAFT_SAM, packageReady: true, folderPath: 'Globex/ML Engineer', replyPlan: replyPlan() }),
      { onLeadActioned },
    )
    await click(manage(rows(host)[0]))
    const form = panel(rows(host)[0])!
    expect(form.querySelector<HTMLSelectElement>('.manage-lead-action select')!.value).toBe('following_up:send_resume')
    expect(replyBox(form)!.value).toBe(DRAFT_SAM)
    expect(findButton(form, 'Show résumé & cover letter')).toBeDefined()

    const sent = button(form, 'Package sent?')
    expect(href(sent)).toBe(`mps://mark?key=${encodeURIComponent(GLOBEX_KEY)}&channel=email`)
    await click(sent)
    expect(onLeadActioned).toHaveBeenCalledWith(`send:${GLOBEX_KEY}`, true)
    expect(findButton(form, 'Package sent ✓')).toBeDefined()
  })

  it('marks a LinkedIn lead\'s package sent on LinkedIn, or through the link the page data supplies', async () => {
    const view = await show(
      send({ channel: 'linkedin', draftReply: DRAFT_SAM, packageReady: true, replyPlan: replyPlan() }),
    )
    await click(manage(rows(view.host)[0]))
    expect(href(button(view.host, 'Package sent?'))).toBe(
      `mps://mark?key=${encodeURIComponent(GLOBEX_KEY)}&channel=linkedin`,
    )

    await view.rerender(
      queue(
        send({
          draftReply: DRAFT_SAM,
          packageReady: true,
          replyPlan: replyPlan(),
          markSentUrl: 'mps://mark?key=from-page-data',
        }),
      ),
    )
    expect(href(button(view.host, 'Package sent?'))).toBe('mps://mark?key=from-page-data')
  })

  it.each([
    ['is not on disk yet', { packageReady: false }],
    ['was already marked sent', { packageReady: true, packageSent: true }],
  ] satisfies [string, Partial<SendResumeItem>][])('has no Package sent? when the package %s', async (_why, over) => {
    const { host } = await show(send({ draftReply: DRAFT_SAM, replyPlan: replyPlan(), ...over }))
    await click(manage(rows(host)[0]))
    expect(replyBox(panel(rows(host)[0])!)!.value).toBe(DRAFT_SAM)
    expect(findButton(host, 'Package sent?')).toBeUndefined()
  })

  it('keeps a waiting lead\'s row after its package is marked sent', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(
      wait({ followUpDue: true, followupDraft: FOLLOWUP, replyPlan: LEE_EMAIL_PLAN, packageReady: true }),
      { onLeadActioned },
    )
    await click(manage(rows(host)[0]))
    await click(button(host, 'Package sent?'))
    expect(onLeadActioned).toHaveBeenCalledWith(`wait:${INITECH_KEY}`, false)
  })

  const GREETING = 'Hi Pat,\n\nThank you for reaching out about the Data Engineer role at Acme.'
  const CLOSING = 'I wish you the best in filling it.'

  it('offers Decline with the canned letter, and closes the lead on Skip without message', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(clarify({ declineGreeting: GREETING, replyPlan: LINKEDIN_PLAN }), {
      declineReasons: REASONS,
      declineClosing: CLOSING,
      onLeadActioned,
    })
    await click(manage(rows(host)[0]))
    const form = panel(rows(host)[0])!
    const select = form.querySelector<HTMLSelectElement>('.manage-lead-action select')!
    expect([...select.options].map((o) => o.textContent)).toContain('Decline — with message')
    await choose(select, '__decline__')
    expect(replyBox(form)!.value).toBe(`${GREETING} ${REASONS[0].sentence} ${CLOSING}`)

    const skip = button(form, 'Skip without message')
    expect(href(skip)).toBe(`declinelead://decline?key=${encodeURIComponent(ACME_KEY)}&reason=location&letter=0`)
    await click(skip)
    expect(onLeadActioned).toHaveBeenCalledWith(ACME_KEY, true)
    expect(findButton(form, 'Skipped ✓')).toBeDefined()
  })

  it.each([
    ['the lead was already declined', { declineGreeting: GREETING, postDecline: true }, REASONS],
    ['the lead has no decline greeting', {}, REASONS],
    ['the page sent no decline reasons', { declineGreeting: GREETING }, []],
  ] satisfies [string, Partial<ClarifyItem>, DeclineReason[]][])(
    'does not offer Decline when %s',
    async (_why, over, declineReasons) => {
      const { host } = await show(clarify({ replyPlan: LINKEDIN_PLAN, ...over }), { declineReasons })
      await click(manage(rows(host)[0]))
      const select = panel(rows(host)[0])!.querySelector<HTMLSelectElement>('.manage-lead-action select')!
      expect([...select.options].map((o) => o.value)).not.toContain('__decline__')
      expect(select.options.length).toBeGreaterThan(1)
    },
  )

  it('lists the lead\'s contacts to choose who to write to', async () => {
    const senders: LeadSender[] = [
      {
        id: 1,
        name: 'Pat Example',
        role: 'recruiter',
        primary: true,
        latestAt: '2026-11-03T10:00:00+00:00',
        messages: [{ at: '2026-11-03T10:00:00+00:00', summary: 'Contract role', body: PITCH }],
      },
      { id: 2, name: 'Robin Example', role: 'hiring_manager', primary: false, latestAt: '', messages: [] },
    ]
    const { host } = await show(clarify({ draftReply: DRAFT, replyPlan: LINKEDIN_PLAN, senders }))
    await click(manage(rows(host)[0]))
    const chooser = [...panel(rows(host)[0])!.querySelectorAll('label.manage-lead-field')].find((l) =>
      l.textContent?.startsWith('Sender/contact:'),
    )!
    const options = [...chooser.querySelectorAll('option')].map((o) => o.textContent ?? '')
    expect(options).toHaveLength(2)
    expect(options[0]).toMatch(/^Pat Example — last wrote /)
    expect(options[1]).toBe('Robin Example (hiring manager) — no messages yet')
  })
})

describe('ContactPriorityQueue steps for an unmatched pitch', () => {
  it('opens and closes the pitch with its editable reply', async () => {
    const { host } = await show(unmatched())
    const r = rows(host)[0]
    expect(detail(r)).toBeNull()

    await click(primary(r))
    expect(card(r).className).toBe('priority-row open')
    expect(detail(r)!.querySelector('details.original-message summary')?.textContent).toBe(
      'Original message from Pat Example',
    )
    expect(detail(r)!.querySelector('pre.original-message-body')?.textContent).toBe(PITCH)
    const area = replyBox(detail(r)!)!
    expect(area.getAttribute('aria-label')).toBe('Reply message (editable)')
    expect(area.value).toBe(DRAFT)
    expect(area.getAttribute('rows')).toBe('6')

    // The box grows with the text: one row more than its lines.
    await type(area, 'one\ntwo\nthree\nfour\nfive\nsix\nseven\neight')
    expect(replyBox(detail(r)!)!.getAttribute('rows')).toBe('9')

    await click(primary(r))
    expect(detail(r)).toBeNull()
    expect(card(r).className).toBe('priority-row')
  })

  it('opens one pitch at a time', async () => {
    const items = [...unmatched(), ...unmatched({ messageId: 'imap:INBOX:4343', subject: 'Another role' })]
    const { host } = await show(items)
    await click(primary(row(host, 'Contract role')))
    await click(primary(row(host, 'Another role')))
    expect(detail(row(host, 'Contract role'))).toBeNull()
    expect(detail(row(host, 'Another role'))).not.toBeNull()
  })

  it('calls an unnamed sender "recruiter" and leaves the original out when the pitch has no text', async () => {
    const view = await show(unmatched({ recruiterName: '' }))
    await click(primary(view.host))
    expect(view.host.querySelector('details.original-message summary')?.textContent).toBe(
      'Original message from recruiter',
    )

    await view.rerender(queue(unmatched({ recruiterName: '', messageBody: '   ' })))
    expect(view.host.querySelector('details.original-message')).toBeNull()
  })

  it('gives an empty reply box when no draft was generated, with nothing to copy or log yet', async () => {
    const { host } = await show(unmatched({ draftReply: undefined }))
    await click(primary(host))
    expect(detail(rows(host)[0])!.querySelector('.empty-hint')?.textContent).toBe(NO_DRAFT_HINT)
    expect(replyBox(host)!.value).toBe('')
    expect((button(host, 'Copy message') as HTMLButtonElement).disabled).toBe(true)
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
  })

  it('records what is written into the empty box of a pitch with no draft', async () => {
    const posted = stubLogApi()
    const onReplyRecorded = vi.fn()
    const { host } = await show(unmatched({ draftReply: undefined }), { onReplyRecorded })
    await click(primary(host))
    await type(replyBox(host)!, 'Hi Pat, Tuesday works.')
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(false)
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      {
        scheme: 'recordreply',
        message_id: MESSAGE_ID,
        name: 'Pat Example',
        text: 'Hi Pat, Tuesday works.',
        channel: 'linkedin',
      },
    ])
    expect(onReplyRecorded).toHaveBeenCalledTimes(1)
  })

  it('turns Send message on after the copy, pointing at the LinkedIn conversation', async () => {
    const { host } = await show(unmatched())
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    expect(button(steps, 'Send message').tagName).toBe('SPAN')

    await copyMessage(steps)
    const sendLink = button(steps, 'Send message')
    expect(sendLink.tagName).toBe('A')
    expect(href(sendLink)).toBe(THREAD_URL)
    expect(steps.querySelector('.send-how')?.textContent).toBe('Paste into the thread.')
  })

  it('writes a quality fix back into the reply', async () => {
    const { host } = await show(unmatched())
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    await click(button(steps, 'Copy message'))
    expect(steps.querySelector('.quality-title')?.textContent).toBe('Quality check — 1 suggestion before you copy')

    await click(button(steps, 'Apply fix'))
    const fixed = replyBox(steps)!.value
    expect(fixed.startsWith(`${DRAFT}\n\nBest, `)).toBe(true)
    expect(steps.querySelector('.quality-title')).toBeNull()
  })

  it('records the reply to a LinkedIn pitch, as edited, and tells the page', async () => {
    const posted = stubLogApi()
    const onReplyRecorded = vi.fn()
    const onReplySent = vi.fn()
    const items = unmatched()
    const { host } = await show(items, { onReplyRecorded, onReplySent })
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    const edited = `${DRAFT}\n\nTuesday works.`
    await type(replyBox(steps)!, edited)
    await click(button(steps, 'Message sent?'))
    expect(posted).toEqual([
      {
        url: '/api/message-sent',
        body: { scheme: 'recordreply', message_id: MESSAGE_ID, name: 'Pat Example', text: edited, channel: 'linkedin' },
      },
    ])
    expect(onReplyRecorded).toHaveBeenCalledTimes(1)
    expect(onReplyRecorded).toHaveBeenCalledWith(items[0])
    expect(onReplySent).not.toHaveBeenCalled()
    expect((button(steps, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
  })

  it('shows why and does not tell the page when the reply could not be recorded', async () => {
    stubLogApi({ ok: false, error: 'No such inbound message.' })
    const onReplyRecorded = vi.fn()
    const { host } = await show(unmatched(), { onReplyRecorded })
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    await click(button(steps, 'Message sent?'))
    expect(steps.querySelector('.quality-review[role="status"]')?.textContent).toBe('No such inbound message.')
    expect(onReplyRecorded).not.toHaveBeenCalled()
    expect(findButton(steps, 'Message sent?')).toBeDefined()
  })

  it('treats an email pitch that came through LinkedIn\'s relay as a LinkedIn reply', async () => {
    const posted = stubLogApi()
    const { host } = await show(unmatched({ channel: 'email', emailIsLinkedInRelay: true }), {
      onReplyRecorded: vi.fn(),
    })
    await click(primary(host))
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.body.scheme)).toEqual(['recordreply'])
  })

  it('locks Message sent once the page knows the reply was recorded, and shows it logging until then', async () => {
    const items = unmatched()
    const view = await show(items, { replyRecordPending: { [MESSAGE_ID]: 1 } })
    await click(primary(view.host))
    expect(findButton(view.host, 'Logging…')).toBeDefined()

    await view.rerender(
      queue(items, { replyRecordPending: { [MESSAGE_ID]: 1 }, replySentDone: { [MESSAGE_ID]: true } }),
    )
    expect(findButton(view.host, 'Logging…')).toBeUndefined()
    expect((button(view.host, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
  })

  it('asks the page to scan the Sent folder for an email pitch instead of posting anything', async () => {
    const onReplySent = vi.fn()
    const onReplyRecorded = vi.fn()
    const items = unmatched({ channel: 'email', messageId: 'gmail:abc123', replyPlan: PAT_EMAIL_PLAN })
    const { host } = await show(items, { onReplySent, onReplyRecorded })
    await click(primary(host))
    await click(button(host, 'Message sent?'))
    expect(onReplySent).toHaveBeenCalledTimes(1)
    expect(onReplySent).toHaveBeenCalledWith(items[0])
    expect(onReplyRecorded).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('shows that scan running, and has no Message sent to click when the page cannot scan', async () => {
    const items = unmatched({ channel: 'email', messageId: 'gmail:abc123', replyPlan: PAT_EMAIL_PLAN })
    const view = await show(items, { onReplySent: vi.fn(), replyScanningId: 'gmail:abc123' })
    await click(primary(view.host))
    expect((button(view.host, 'Logging…') as HTMLButtonElement).disabled).toBe(true)

    await view.rerender(queue(items, { onReplySent: vi.fn(), replyScanningId: 'some-other-row' }))
    expect((button(view.host, 'Message sent?') as HTMLButtonElement).disabled).toBe(false)

    await view.rerender(queue(items))
    expect((button(view.host, 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
  })

  it('keeps Message sent off while the page is busy, because the page would ignore the scan request', async () => {
    // App drops onReplySent while it is regenerating, scanning another row or
    // checking the inbox; a click then must not show a tick for a scan that never ran.
    const onReplySent = vi.fn()
    const items = unmatched({ channel: 'email', messageId: 'gmail:abc123', replyPlan: PAT_EMAIL_PLAN })
    const view = await show(items, { onReplySent, replyScanningId: 'some-other-row', replyScanBusy: true })
    await click(primary(view.host))
    const off = button(view.host, 'Message sent?') as HTMLButtonElement
    expect(off.disabled).toBe(true)
    await click(off)
    expect(onReplySent).not.toHaveBeenCalled()
    expect(findButton(view.host, 'Message sent ✓')).toBeUndefined()

    await view.rerender(queue(items, { onReplySent }))
    await click(button(view.host, 'Message sent?'))
    expect(onReplySent).toHaveBeenCalledTimes(1)
  })

  it('locks Message sent by the reply id when the pitch has no message id', async () => {
    const items = unmatched({ kind: 'lead', messageId: undefined, replyId: 'reply-77' })
    const { host } = await show(items, { onReplySent: vi.fn(), replySentDone: { 'reply-77': true }, declineReasons: REASONS })
    await click(primary(host))
    expect((button(host, 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
    // Nothing to decline against without the inbound message's id.
    expect(host.querySelector('.unmatched-decline')).toBeNull()
    expect(href(button(host, 'Dismiss / marked replied'))).toBe('dlr://dismiss?kind=lead')
  })

  it('declines the pitch with a reason, without a letter, and drops the row', async () => {
    const onLeadActioned = vi.fn()
    const view = await show(unmatched(), { declineReasons: REASONS, onLeadActioned })
    await click(primary(view.host))
    const decline = view.host.querySelector<HTMLAnchorElement>('.unmatched-decline a.btn')!
    const url = new URL(href(decline)!)
    expect(url.protocol).toBe('declinelead:')
    expect(Object.fromEntries(url.searchParams)).toEqual({
      message_id: MESSAGE_ID,
      reason: 'location',
      channel: 'linkedin',
      letter: '0',
      title: 'Contract role',
      contact_name: 'Pat Example',
    })
    await click(decline)
    expect(onLeadActioned).toHaveBeenCalledWith(MESSAGE_ID, true)

    await view.rerender(queue(unmatched(), { onLeadActioned }))
    expect(view.host.querySelector('.unmatched-decline')).toBeNull()
  })

  it('dismisses the pitch through the dismiss helper and drops the row', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(unmatched(), { onLeadActioned })
    await click(primary(host))
    const dismiss = button(host, 'Dismiss / marked replied')
    expect(href(dismiss)).toBe(`dlr://dismiss?kind=unmatched&message_id=${encodeURIComponent(MESSAGE_ID)}`)
    await click(dismiss)
    expect(onLeadActioned).toHaveBeenCalledWith(MESSAGE_ID, true)
    expect(followed).toEqual([`dlr://dismiss?kind=unmatched&message_id=${encodeURIComponent(MESSAGE_ID)}`])
  })

  it('lists the other ways to send under the main one, copying first for the ones that cannot be filled in', async () => {
    const gmailThread = 'https://mail.google.com/mail/u/1/#inbox/abc123'
    const plan = replyPlan({
      recipient: recipient({ email: 'pat@acme.example', threadUrl: THREAD_URL, phone: '801-555-0142' }),
      subject: 'RE: Contract role',
      routes: [
        { kind: 'compose', channel: 'email', to: 'pat@acme.example' },
        { kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true },
        { kind: 'text', channel: 'other', to: '801-555-0142' },
        { kind: 'gmail_thread', channel: 'email', to: gmailThread },
      ],
    })
    const { host } = await show(unmatched({ replyPlan: plan }))
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    const others = [...steps.querySelectorAll<HTMLAnchorElement>('.secondary-actions a[target="_blank"]')]
    // The text route sends and logs by itself, so it is not offered here.
    expect(others.map((a) => a.textContent)).toEqual(['Reply on LinkedIn — Paste into the thread.', 'Reply in Gmail'])
    expect(others.map(href)).toEqual([THREAD_URL, gmailThread])
    expect(others[0].title).toBe(
      'Click "Reply on LinkedIn". The thread opens and the message is copied. Paste it and press Send.',
    )

    await click(others[0])
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith(DRAFT)
    expect(followed).toEqual([THREAD_URL])

    // The main route is email: the page sends it itself after a confirm step.
    await copyMessage(steps)
    await click(button(steps, 'Send message'))
    expect(steps.querySelector('.send-confirm')?.textContent).toContain(
      'Send this message to pat@acme.example from shawn.becker@spexture.com?',
    )
  })

  it('makes a secondary email route the main one, sent from the page with the edited reply', async () => {
    const plan = replyPlan({
      channel: 'linkedin',
      recipient: recipient({ email: 'pat@acme.example', threadUrl: THREAD_URL }),
      subject: 'RE: Contract role',
      routes: [
        { kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true },
        { kind: 'compose', channel: 'email', to: 'pat@acme.example' },
      ],
    })
    const { host } = await show(unmatched({ replyPlan: plan }))
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    await type(replyBox(steps)!, 'Hi Pat,\n\nTuesday works.')
    const email = button(steps, 'Email Pat')
    expect(email.tagName).toBe('BUTTON')
    await click(email)
    expect(writeText).not.toHaveBeenCalled()
    expect(findButton(steps, 'Email Pat')).toBeUndefined()
    expect(steps.querySelector('.send-how')?.textContent).toBe('sends from shawn.becker@spexture.com')
    // The LinkedIn thread it replaced is now the secondary link.
    expect(steps.querySelector<HTMLAnchorElement>('.secondary-actions a')?.getAttribute('href')).toBe(THREAD_URL)

    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({ ok: true, from: 'shawn.becker@spexture.com', to: 'pat@acme.example', attached: [], filed: true, logged: true }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await copyMessage(steps)
    await click(button(steps, 'Send message'))
    await click(button(steps, 'Send now'))
    await flush()
    const posted = fetchMock.mock.calls.find(([url]) => url === '/api/send-email')!
    expect(JSON.parse(posted[1].body)).toMatchObject({
      to: 'pat@acme.example',
      subject: 'RE: Contract role',
      body: 'Hi Pat,\n\nTuesday works.',
    })
  })

  it('copies nothing for a paste-in route when there is no reply text', async () => {
    const plan = replyPlan({
      recipient: recipient({ email: 'pat@acme.example', threadUrl: THREAD_URL }),
      routes: [
        { kind: 'compose', channel: 'email', to: 'pat@acme.example' },
        { kind: 'thread', channel: 'linkedin', to: THREAD_URL, linkedin: true },
      ],
    })
    const { host } = await show(unmatched({ replyPlan: plan, draftReply: undefined }))
    await click(primary(host))
    await click(button(host, 'Reply on LinkedIn — Paste into the thread.'))
    expect(writeText).not.toHaveBeenCalled()
  })

  it('has no route links, and Send message stays off, when the pitch has no way to answer on file', async () => {
    const { host } = await show(unmatched({ replyPlan: undefined }))
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    expect(steps.querySelectorAll('.secondary-actions a[target="_blank"]')).toHaveLength(0)
    await copyMessage(steps)
    expect(button(steps, 'Send message').title).toBe('No email, LinkedIn or phone found')
  })
})

describe('ContactPriorityQueue steps for a tracked Clarify lead with no draft', () => {
  it('logs the reply on the lead through the lead-status helper and drops the row', async () => {
    const posted = stubLogApi()
    const onLeadActioned = vi.fn()
    const view = await show(clarify({ status: 'pursued', channel: 'email', messageId: 'gmail:abc123' }), {
      onLeadActioned,
      declineReasons: REASONS,
    })
    await click(primary(view.host))
    await type(replyBox(view.host)!, 'Hi Pat, Tuesday works.')
    await click(button(view.host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      {
        scheme: 'leadstatus',
        key: ACME_KEY,
        status: 'pursued',
        sent_channel: 'email',
        sent_message: 'Hi Pat, Tuesday works.',
      },
    ])
    // The row is known to the page by the inbound message it answers.
    expect(onLeadActioned).toHaveBeenCalledWith('gmail:abc123', true)
    // A tracked lead declines from Manage lead, not from the pitch's reason picker.
    expect(view.host.querySelector('.unmatched-decline')).toBeNull()
  })

  it('logs it as a LinkedIn message on a new lead by default', async () => {
    const posted = stubLogApi()
    const { host } = await show(clarify())
    await click(primary(host))
    await type(replyBox(host)!, 'Hi Pat, Tuesday works.')
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      {
        scheme: 'leadstatus',
        key: ACME_KEY,
        status: 'new',
        sent_channel: 'linkedin',
        sent_message: 'Hi Pat, Tuesday works.',
      },
    ])
  })

  it('keeps Message sent? off, and sends nothing, while the reply box is empty', async () => {
    // The server refuses a send with a channel and no text, so the click used
    // to end in an error every time. The box is where the text comes from.
    const posted = stubLogApi()
    const onLeadActioned = vi.fn()
    const { host } = await show(clarify(), { onLeadActioned })
    await click(primary(host))
    expect(detail(rows(host)[0])!.querySelector('.empty-hint')?.textContent).toBe(NO_DRAFT_HINT)
    expect(replyBox(host)!.value).toBe('')
    const sent = button(host, 'Message sent?') as HTMLButtonElement
    expect(sent.disabled).toBe(true)
    await click(sent)
    expect(posted).toEqual([])
    expect(onLeadActioned).not.toHaveBeenCalled()

    await type(replyBox(host)!, '   ')
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
    await type(replyBox(host)!, 'Hi Pat.')
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(false)
  })

  it('dismisses by lead key', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(clarify({ messageId: 'gmail:abc123' }), { onLeadActioned })
    await click(primary(host))
    const dismiss = button(host, 'Dismiss / marked replied')
    expect(href(dismiss)).toBe(
      `dlr://dismiss?kind=lead&key=${encodeURIComponent(ACME_KEY)}&message_id=${encodeURIComponent('gmail:abc123')}`,
    )
    await click(dismiss)
    expect(onLeadActioned).toHaveBeenCalledWith('gmail:abc123', true)
  })
})

describe('ContactPriorityQueue steps for Send résumé', () => {
  it('walks through generating the package, opening its folder and sending the message', async () => {
    const { host } = await show(
      send({ draftReply: DRAFT_SAM, folderPath: 'Globex/ML Engineer', replyPlan: replyPlan() }),
    )
    await click(primary(host))
    const steps = [...detail(rows(host)[0])!.querySelectorAll('.step-list > li')]
    expect(steps).toHaveLength(3)
    expect(steps[0].textContent).toContain('Generate package — résumé + cover are not on disk yet')
    expect(href(button(steps[1], 'Open in Finder'))).toBe('smb://mini1.local/Resumes/2026/Globex/ML%20Engineer')
    expect(steps[2].textContent).toContain(
      'Send the message to Sam Example (sam@globex.example) — attach résumé + cover letter, then click Message sent? and Package sent?',
    )
    expect(replyBox(steps[2])!.value).toBe(DRAFT_SAM)
    expect(findButton(steps[2], 'Package sent?')).toBeUndefined()
    expect(findButton(steps[2], 'Show résumé & cover letter')).toBeUndefined()
  })

  it('skips the generate step and offers Package sent? once the package is on disk', async () => {
    const onLeadActioned = vi.fn()
    const { host } = await show(
      send({ draftReply: DRAFT_SAM, folderPath: 'Globex/ML Engineer', packageReady: true, replyPlan: replyPlan() }),
      { onLeadActioned },
    )
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    expect(steps.querySelectorAll('.step-list > li')).toHaveLength(2)
    expect(steps.textContent).not.toContain('Generate package')
    expect(findButton(steps, 'Show résumé & cover letter')).toBeDefined()

    const sent = button(steps, 'Package sent?')
    expect(href(sent)).toBe(`mps://mark?key=${encodeURIComponent(GLOBEX_KEY)}&channel=email`)
    await click(sent)
    expect(onLeadActioned).toHaveBeenCalledWith(`send:${GLOBEX_KEY}`, true)
    expect(findButton(steps, 'Package sent ✓')).toBeDefined()
  })

  it('says so when the lead has no folder, and calls an unknown contact "recruiter"', async () => {
    const { host } = await show(send({ recruiterName: '', recruiterEmail: '' }))
    await click(primary(host))
    const steps = [...detail(rows(host)[0])!.querySelectorAll('.step-list > li')]
    expect(steps[1].querySelector('span.btn.disabled')?.textContent).toBe('No folder path')
    expect(findButton(steps[1], 'Open in Finder')).toBeUndefined()
    expect(steps[2].textContent).toContain('Send the message to recruiter — attach résumé + cover letter')
    // No generated draft: an empty box to write or paste into, nothing to copy or log yet.
    expect(steps[2].querySelector('.empty-hint')?.textContent?.trim()).toBe(NO_DRAFT_HINT)
    expect(replyBox(steps[2])!.value).toBe('')
    expect((button(steps[2], 'Copy message') as HTMLButtonElement).disabled).toBe(true)
    expect((button(steps[2], 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
  })

  it('logs what is written into the empty box of a Send résumé card with no draft', async () => {
    const posted = stubLogApi()
    const { host } = await show(send())
    await click(primary(host))
    await type(replyBox(host)!, 'Hi Sam, the résumé is attached.')
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      {
        scheme: 'leadstatus',
        key: GLOBEX_KEY,
        status: 'package_generated',
        sent_channel: 'email',
        sent_message: 'Hi Sam, the résumé is attached.',
      },
    ])
  })

  it('sends by email after the copy, with the edited message filled in', async () => {
    const { host } = await show(send({ draftReply: DRAFT_SAM, replyPlan: replyPlan() }))
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    const edited = `${DRAFT_SAM}\n\nHappy to talk any afternoon.`
    await type(replyBox(steps)!, edited)
    expect(replyBox(steps)!.getAttribute('rows')).toBe('6')
    await copyMessage(steps)
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({ ok: true, from: 'shawn.becker@spexture.com', to: 'sam@globex.example', attached: [], filed: true, logged: true }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await click(button(steps, 'Send message'))
    await click(button(steps, 'Send now'))
    await flush()
    const posted = fetchMock.mock.calls.find(([url]) => url === '/api/send-email')!
    expect(JSON.parse(posted[1].body)).toMatchObject({
      to: 'sam@globex.example',
      subject: 'RE: Globex ML Engineer',
      body: edited,
    })
  })

  it('writes a quality fix back into the message', async () => {
    const { host } = await show(send({ draftReply: DRAFT_SAM, replyPlan: replyPlan() }))
    await click(primary(host))
    const steps = detail(rows(host)[0])!
    await click(button(steps, 'Copy message'))
    await click(button(steps, 'Apply fix'))
    expect(replyBox(steps)!.value.startsWith(`${DRAFT_SAM}\n\nBest, `)).toBe(true)
  })

  it('logs the message as sent on the lead, at "package generated" unless the lead has a status', async () => {
    const posted = stubLogApi()
    const view = await show(send({ draftReply: DRAFT_SAM, replyPlan: replyPlan() }))
    await click(primary(view.host))
    await click(button(view.host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      {
        scheme: 'leadstatus',
        key: GLOBEX_KEY,
        status: 'package_generated',
        sent_channel: 'email',
        sent_message: DRAFT_SAM,
      },
    ])
    expect(findButton(view.host, 'Message sent ✓')).toBeDefined()
  })

  it('logs a LinkedIn lead\'s message under its own status and channel', async () => {
    const posted = stubLogApi()
    const { host } = await show(
      send({ draftReply: DRAFT_SAM, replyPlan: replyPlan(), status: 'pursued', channel: 'linkedin' }),
    )
    await click(primary(host))
    await click(button(host, 'Message sent?'))
    expect(posted.map((p) => p.body)).toEqual([
      { scheme: 'leadstatus', key: GLOBEX_KEY, status: 'pursued', sent_channel: 'linkedin', sent_message: DRAFT_SAM },
    ])
  })

  it('has nothing to log against, and no Manage lead, for a row with no lead key', async () => {
    const [item] = send({ draftReply: DRAFT_SAM, replyPlan: replyPlan(), packageReady: true })
    const { host } = await show([{ ...item, normalizedKey: undefined }])
    expect(actions(rows(host)[0])).toEqual(['Apply ▾', 'History'])
    await click(primary(host))
    expect((button(host, 'Message sent?') as HTMLButtonElement).disabled).toBe(true)
    expect(findButton(host, 'Package sent?')).toBeUndefined()
  })
})
