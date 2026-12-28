import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import { leadAnchorId, scrollToLeadRow } from './lib/links'
import { OFFICE_URL, button, choose, cleanup, click, findButton, flush, jsonResponse, mount, setPageUrl, type } from './testing/dom'
import {
  THREAD_URL,
  archivedLead,
  clarifyItem,
  decideLead,
  payload,
  sendResumeItem,
  waitItem,
} from './testing/fixtures'
import type { WorkflowPayload } from './types'

vi.mock('@tanstack/react-virtual', async () => await import('./testing/virtual'))
vi.mock('./lib/links', async (original) => ({
  ...(await original<typeof import('./lib/links')>()),
  scrollToLeadRow: vi.fn(),
}))

const T0 = '2026-11-05T10:00:00.000Z'
const NOW = Date.parse('2026-11-05T10:05:00.000Z')
const ACK_STORAGE_KEY = 'pending-actions.replySentAck'

/** An email pitch with no lead behind it: Message sent? starts a Sent-folder scan. */
const UNMATCHED_EMAIL = clarifyItem({
  kind: 'unmatched',
  channel: 'email',
  normalizedKey: undefined,
  company: '',
  title: '',
  subject: 'Contract role',
  recruiterName: 'Robin Example',
  messageId: 'gmail-900',
  draftReply: 'Hi Robin,\n\nThanks for the note.',
  messageBody: 'Are you open to a contract role?',
  replyDue: true,
  todayRank: 1,
  todayTier: 1,
  todayLabel: 'Answer today',
})

/** A LinkedIn pitch with no lead behind it: Message sent? records the reply (RecordReply). */
const UNMATCHED_LINKEDIN = clarifyItem({
  ...UNMATCHED_EMAIL,
  channel: 'linkedin',
  recruiterName: 'Jamie Example',
  messageId: 'li-700',
  threadUrl: THREAD_URL,
  draftReply: 'Hi Jamie,\n\nThanks for the note.',
})

function standard(over: Parameters<typeof payload>[0] = {}): WorkflowPayload {
  return payload({
    clarify: [clarifyItem({ todayRank: 2, todayTier: 1, todayLabel: 'Answer today', status: 'new', duplicateCount: 1, duplicateKeys: ['acme inc::data engineer'] })],
    sendResume: [sendResumeItem({ todayRank: 3, todayTier: 2, todayLabel: 'Send résumé', status: 'package_generated', ageDays: 4 })],
    waitSchedule: [waitItem({ todayRank: 4, todayTier: 3, todayLabel: 'Waiting', status: 'applied', ageDays: 9 })],
    decideApply: { readyToApply: [decideLead({ todayRank: 5, todayTier: 4, todayLabel: 'Decide', status: 'new', ageDays: 1 })] },
    archivedLeads: [
      archivedLead({ decidedAt: '2026-10-01T09:00:00+00:00' }),
      archivedLead({
        normalizedKey: 'acme inc::data engineer',
        company: 'Acme Inc',
        title: 'Data Engineer',
        duplicateOfKey: 'acme::data engineer',
        duplicateOfCompany: 'Acme',
        duplicateOfTitle: 'Data Engineer',
        decidedAt: '2026-10-03T09:00:00+00:00',
      }),
      archivedLead({
        normalizedKey: 'orphan::copy',
        company: 'Orphan',
        title: 'Copy',
        duplicateOfKey: 'gone::lead',
        duplicateOfTitle: 'Gone',
      }),
    ],
    ...over,
    rest: { generatedAt: T0, totalLeads: 7, ...over.rest },
  })
}

/** What the fake server returns for /pending-actions.json; tests replace it to simulate a regenerate. */
let served: WorkflowPayload | { status: number }
let host: HTMLElement
/** Custom-scheme links the page fired through a hidden frame. */
let fired: string[]
const fetchMock = vi.fn()
const posted: Record<string, string>[] = []

function fetchUrls(): string[] {
  return fetchMock.mock.calls.map((c) => String(c[0]))
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
  await flush()
}

async function start(data: WorkflowPayload | { status: number } = standard()) {
  served = data
  host = (await mount(<App />)).host
}

/** Change the address and wait for the hashchange event happy-dom sends a moment later,
 * so it cannot arrive in the middle of whatever the test does next. */
async function goTo(url: string) {
  const changed = new Promise<void>((resolve) => {
    window.addEventListener('hashchange', () => resolve(), { once: true })
  })
  setPageUrl(url)
  await act(async () => {
    await changed
  })
  await flush()
}

function rows(): HTMLElement[] {
  return [...host.querySelectorAll<HTMLElement>('li.priority-row-slot')]
}
function rowKeys(): (string | null)[] {
  return rows().map((r) => r.getAttribute('data-lead-key'))
}
function rowFor(text: string): HTMLElement {
  const found = rows().find((r) => r.textContent?.includes(text))
  if (!found) throw new Error(`no row containing "${text}"`)
  return found
}
function select(label: string): HTMLSelectElement {
  return host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
}
function problem(): string {
  return host.querySelector('.banner.error')?.textContent || ''
}
function regenerated(at: string, over: Parameters<typeof payload>[0] = {}): WorkflowPayload {
  return standard({ ...over, rest: { ...over.rest, generatedAt: at } })
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  vi.setSystemTime(NOW)
  setPageUrl(OFFICE_URL)
  localStorage.clear()
  document.execCommand = () => true
  fired = []
  posted.length = 0
  // The page opens helper links in a hidden frame; happy-dom would try (and fail) to load it.
  const append = document.body.appendChild.bind(document.body)
  vi.spyOn(document.body, 'appendChild').mockImplementation((node) => {
    if (!(node instanceof HTMLIFrameElement)) return append(node)
    fired.push(node.getAttribute('src') || '')
    return node
  })
  fetchMock.mockImplementation(async (url: string, init?: { body?: string }) => {
    if (url.startsWith('/pending-actions.json')) {
      return 'status' in served ? jsonResponse({}, false, served.status) : jsonResponse(served)
    }
    if (url === '/api/conversations') return jsonResponse({ ok: true, threads: [] })
    if (url === '/api/message-sent') {
      posted.push(JSON.parse(init?.body || '{}') as Record<string, string>)
      return jsonResponse({ ok: true })
    }
    throw new Error(`unexpected request to ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('App: loading the page data', () => {
  it('says it is loading, then shows the header clocks and the ranked active leads', async () => {
    let finish: (r: Response) => void = () => {}
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (finish = resolve)))
    await start()
    expect(host.querySelector('.loading')?.textContent).toBe('Loading workflow…')
    expect(fetchMock).toHaveBeenCalledWith(`/pending-actions.json?_=${NOW}`, { cache: 'no-store' })

    await act(async () => finish(jsonResponse(served)))
    await flush()
    expect(host.querySelector('.loading')).toBeNull()
    const meta = host.querySelector('.top-meta')!.textContent!
    expect(meta).toContain('7 leads')
    expect(meta).toContain('last generated 00:05:00 ago')
    expect(meta).toContain('next auto-generate in 00:55:00')
    expect(rowKeys()).toEqual(['acme::data engineer', 'globex::ml engineer', 'initech::platform engineer', 'hooli::staff engineer'])
    expect(host.querySelector('.priority-total')!.textContent).toBe('4 shown')
    expect([...host.querySelectorAll('.today-tier-heading')].map((h) => h.textContent)).toEqual([
      'Answer today',
      'Send résumé',
      'Waiting',
      'Decide',
    ])
  })

  it('keeps the clocks ticking every second', async () => {
    await start()
    await advance(2_000)
    const meta = host.querySelector('.top-meta')!.textContent!
    expect(meta).toContain('last generated 00:05:02 ago')
    expect(meta).toContain('next auto-generate in 00:54:58')
  })

  it('shows dashes for an unreadable generated time and "due now" once the hour has passed', async () => {
    await start(standard({ rest: { generatedAt: 'whenever' } }))
    expect(host.querySelector('.top-meta')!.textContent).toContain('last generated —')
    expect(host.querySelector('.top-meta')!.textContent).toContain('next auto-generate —')
    cleanup()
    await start(standard({ rest: { generatedAt: '2026-11-05T08:00:00.000Z' } }))
    expect(host.querySelector('.top-meta')!.textContent).toContain('last generated 02:05:00 ago')
    expect(host.querySelector('.top-meta')!.textContent).toContain('next auto-generate due now')
  })

  it('explains how to make the data file when it cannot be loaded', async () => {
    await start({ status: 404 })
    expect(problem()).toBe(
      'Problem. 404 loading /pending-actions.json. Run: python scripts/render_pending_actions.py --no-rescore',
    )
    expect(host.querySelector('.loading')).toBeNull()
    expect(rows()).toHaveLength(0)
  })

  it('shows the schedule health line from the data', async () => {
    await start(standard({ rest: { scheduleHealth: { level: 'halted', summary: 'HALTED since 09:00.' } } }))
    expect(host.querySelector('.banner.health-halted')!.textContent).toBe('HALTED since 09:00.')
  })

  it('reads the data again every minute without being asked, and ignores a failed read', async () => {
    await start()
    served = regenerated('2026-11-05T10:05:30.000Z', { rest: { totalLeads: 8 } })
    await advance(60_000)
    expect(host.querySelector('.top-meta')!.textContent).toContain('8 leads')
    served = { status: 500 }
    await advance(60_000)
    expect(problem()).toBe('')
    expect(host.querySelector('.top-meta')!.textContent).toContain('8 leads')
  })
})

describe('App: section, status and sort', () => {
  it('shows closed leads when the Closed section is picked, with any status', async () => {
    await start()
    expect([...select('Filter leads by section').options].map((o) => o.textContent)).toEqual([
      'All work (4)',
      'Answer today (1)',
      'Send résumé (1)',
      'Waiting (1)',
      'Decide (1)',
      'Duplicates (0)',
      'Closed (0)',
    ])
    await choose(select('Filter leads by section'), 'archived')
    expect(select('Filter leads by status').value).toBe('any')
    expect(rowKeys()).toEqual(['acme inc::data engineer', 'umbrella::analyst', 'orphan::copy'])
    expect(host.querySelector('.priority-total')!.textContent).toBe('3 shown')
  })

  it('goes back to All work when a single status is picked', async () => {
    await start()
    await choose(select('Filter leads by section'), 'tier-3')
    expect(rowKeys()).toEqual(['initech::platform engineer'])
    await choose(select('Filter leads by status'), 'skipped')
    expect(select('Filter leads by section').value).toBe('all')
    expect(rowKeys()).toEqual(['acme inc::data engineer', 'umbrella::analyst', 'orphan::copy'])
    await choose(select('Filter leads by status'), 'any')
    expect(rows()).toHaveLength(7)
  })

  it('sorts by age and drops the section headings while it does', async () => {
    await start()
    await choose(select('Sort leads'), 'age_desc')
    expect(rowKeys()).toEqual(['initech::platform engineer', 'globex::ml engineer', 'acme::data engineer', 'hooli::staff engineer'])
    expect(host.querySelector('.today-tier-heading')).toBeNull()
    await choose(select('Sort leads'), 'age_asc')
    expect(rowKeys()[0]).toBe('hooli::staff engineer')
  })
})

describe('App: Regenerate', () => {
  it('starts the helper, waits for newer data, then shows it', async () => {
    await start()
    const regen = button(host, 'Regenerate') as HTMLButtonElement
    await click(regen)
    expect(fired).toEqual(['refreshpending://run?no_open=1'])
    expect(regen.textContent).toBe('Regenerating…')
    expect(regen.disabled).toBe(true)
    expect((button(host, 'Check inbox now') as HTMLButtonElement).disabled).toBe(true)

    // Same data as before: keep waiting.
    await advance(1_500)
    expect(regen.textContent).toBe('Regenerating…')

    served = regenerated('2026-11-05T10:05:02.000Z', { rest: { totalLeads: 9 } })
    await advance(1_500)
    expect(regen.textContent).toBe('Regenerate')
    expect(regen.disabled).toBe(false)
    expect(host.querySelector('.top-meta')!.textContent).toContain('9 leads')
    expect(problem()).toBe('')
  })

  it('gives up after two minutes and says what to check, even if reads fail meanwhile', async () => {
    await start()
    await click(button(host, 'Regenerate'))
    served = { status: 404 }
    await advance(119_000)
    expect(button(host, 'Regenerating…')).toBeTruthy()
    await advance(2_000)
    expect(problem()).toContain('Regenerate timed out — is tools/refresh-pending installed?')
    expect((button(host, 'Regenerate') as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('App: Check inbox now', () => {
  it('runs the inbox helper and jumps to the lead that appeared', async () => {
    await start()
    await click(button(host, 'Check inbox now'))
    expect(fired).toEqual(['triageimap://run'])
    expect(button(host, 'Checking inbox…').getAttribute('aria-busy')).toBe('true')

    served = regenerated('2026-11-05T10:05:03.000Z', {
      decideApply: {
        readyToApply: [decideLead({ todayRank: 5, todayTier: 4, todayLabel: 'Decide', status: 'new' })],
        needsDecision: [decideLead({ normalizedKey: 'vandelay::architect', company: 'Vandelay', title: 'Architect', todayRank: 6, todayTier: 4, todayLabel: 'Decide' })],
      },
    })
    await advance(1_500)
    expect(button(host, 'Check inbox now')).toBeTruthy()
    expect(scrollToLeadRow).toHaveBeenCalledWith('vandelay::architect')
    const landed = rowFor('Vandelay')
    expect(landed.querySelector('.priority-row')!.className).toContain('lead-highlight')

    // The flash is over after 4.5 seconds.
    await advance(4_500)
    expect(rowFor('Vandelay').querySelector('.priority-row')!.className).not.toContain('lead-highlight')
  })

  it('says so when nothing new arrived', async () => {
    await start()
    await click(button(host, 'Check inbox now'))
    served = regenerated('2026-11-05T10:05:03.000Z')
    await advance(1_500)
    expect(problem()).toContain('no new lead appeared')
    expect(scrollToLeadRow).not.toHaveBeenCalled()
  })

  it('jumps to a new lead that landed in Closed', async () => {
    await start()
    await click(button(host, 'Check inbox now'))
    served = regenerated('2026-11-05T10:05:03.000Z', {
      archivedLeads: [archivedLead({ normalizedKey: 'vandelay::importer', company: 'Vandelay', title: 'Importer', status: 'rejected' })],
    })
    await advance(1_500)
    expect(select('Filter leads by section').value).toBe('archived')
    expect(select('Filter leads by status').value).toBe('rejected')
    expect(rowKeys()).toEqual(['vandelay::importer'])
  })

  it('gives up after four minutes', async () => {
    await start()
    await click(button(host, 'Check inbox now'))
    await advance(241_000)
    expect(problem()).toContain('Check inbox now timed out — is tools/triage-imap-now installed?')
  })
})

describe('App: Message sent? on a pitch with no lead', () => {
  async function openSteps(name: string) {
    await click(rowFor(name).querySelector<HTMLElement>('[data-primary]')!)
  }

  it('scans the Sent folder for an email pitch and remembers that it was answered', async () => {
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await openSteps('Robin Example')
    await click(button(rowFor('Robin Example'), 'Message sent?'))
    expect(fired).toEqual(['replysent://run'])
    expect((button(host, 'Regenerate') as HTMLButtonElement).disabled).toBe(true)
    expect(button(rowFor('Robin Example'), 'Logging…')).toBeTruthy()

    served = regenerated('2026-11-05T10:05:04.000Z', { clarify: [UNMATCHED_EMAIL] })
    await advance(1_500)
    expect((button(host, 'Regenerate') as HTMLButtonElement).disabled).toBe(false)
    expect(JSON.parse(localStorage.getItem(ACK_STORAGE_KEY)!)).toEqual({ 'gmail-900': true })
    expect((button(rowFor('Robin Example'), 'Message sent ✓') as HTMLButtonElement).disabled).toBe(true)
  })

  it('gives up on the scan after three minutes without marking it answered', async () => {
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await openSteps('Robin Example')
    await click(button(rowFor('Robin Example'), 'Message sent?'))
    await advance(181_000)
    expect(problem()).toContain('Reply sent timed out — is tools/reply-sent installed?')
    expect(localStorage.getItem(ACK_STORAGE_KEY)).toBeNull()
  })

  it('shows a pitch as answered from an earlier visit, and ignores unreadable saved state', async () => {
    localStorage.setItem(ACK_STORAGE_KEY, JSON.stringify({ 'gmail-900': true, 'gmail-901': false }))
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await openSteps('Robin Example')
    expect(button(rowFor('Robin Example'), 'Message sent ✓')).toBeTruthy()
    cleanup()

    localStorage.setItem(ACK_STORAGE_KEY, '{not json')
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await openSteps('Robin Example')
    expect(button(rowFor('Robin Example'), 'Message sent?')).toBeTruthy()
  })

  it('records a LinkedIn reply through the API, then waits for data that no longer shows it as due', async () => {
    await start(standard({ clarify: [UNMATCHED_LINKEDIN] }))
    await openSteps('Jamie Example')
    await click(button(rowFor('Jamie Example'), 'Message sent?'))
    expect(posted).toEqual([
      { scheme: 'recordreply', message_id: 'li-700', name: 'Jamie Example', text: 'Hi Jamie,\n\nThanks for the note.', channel: 'linkedin' },
    ])
    expect(fired).toEqual([])
    expect(localStorage.getItem(ACK_STORAGE_KEY)).toBeNull()

    // Polls every five seconds. Newer data that still shows the reply as due is not a confirmation.
    served = regenerated('2026-11-05T10:05:04.000Z', { clarify: [UNMATCHED_LINKEDIN] })
    await advance(5_000)
    expect(localStorage.getItem(ACK_STORAGE_KEY)).toBeNull()
    served = regenerated('2026-11-05T10:05:09.000Z', { clarify: [{ ...UNMATCHED_LINKEDIN, replyDue: false }] })
    await advance(5_000)
    expect(JSON.parse(localStorage.getItem(ACK_STORAGE_KEY)!)).toEqual({ 'li-700': true })

    // Confirmed: the five-second polling stops.
    const before = fetchUrls().length
    await advance(20_000)
    expect(fetchUrls().length).toBe(before)
  })

  it('stops waiting for a recorded reply after ten minutes', async () => {
    await start(standard({ clarify: [UNMATCHED_LINKEDIN] }))
    await openSteps('Jamie Example')
    await click(button(rowFor('Jamie Example'), 'Message sent?'))
    served = { status: 503 }
    await advance(601_000)
    expect(localStorage.getItem(ACK_STORAGE_KEY)).toBeNull()
    served = standard({ clarify: [UNMATCHED_LINKEDIN] })
    await advance(60_000)
    const calls = fetchUrls().length
    await advance(20_000)
    expect(fetchUrls().length).toBe(calls)
  })
})

describe('App: after an action on a card', () => {
  it('hides the card, waits for its one-card update, and regenerates everything if that never comes', async () => {
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await click(rowFor('Robin Example').querySelector<HTMLElement>('[data-primary]')!)
    const dismiss = button(rowFor('Robin Example'), 'Dismiss / marked replied') as HTMLAnchorElement
    expect(dismiss.getAttribute('href')).toBe('dlr://dismiss?kind=unmatched&message_id=gmail-900')
    await click(dismiss)
    expect(rows().some((r) => r.textContent?.includes('Robin Example'))).toBe(false)
    expect(button(host, 'Regenerating…')).toBeTruthy()
    expect(fired).toEqual([])

    await advance(20_000)
    expect(fired).toEqual(['refreshpending://run?no_open=1'])

    // Data written after the click still lists the card (the helper never ran): it comes back.
    served = regenerated('2026-11-05T10:06:00.000Z', { clarify: [UNMATCHED_EMAIL] })
    await advance(1_500)
    expect(rowFor('Robin Example')).toBeTruthy()
    expect(button(host, 'Regenerate')).toBeTruthy()
  })

  it('does not regenerate everything when the one-card update arrives in time', async () => {
    await start(standard({ clarify: [UNMATCHED_EMAIL] }))
    await click(rowFor('Robin Example').querySelector<HTMLElement>('[data-primary]')!)
    await click(button(rowFor('Robin Example'), 'Dismiss / marked replied'))
    served = regenerated('2026-11-05T10:05:05.000Z', { clarify: [] })
    await advance(1_500)
    expect(button(host, 'Regenerate')).toBeTruthy()
    await advance(30_000)
    expect(fired).toEqual([])
    expect(rows().some((r) => r.textContent?.includes('Robin Example'))).toBe(false)
  })
})

describe('App: duplicates', () => {
  it('shows the leads skipped as duplicates of one lead, and clears that again', async () => {
    await start()
    await click(button(rowFor('Acme'), '1 duplicate'))
    expect(select('Filter leads by section').value).toBe('duplicates_skipped')
    expect(select('Filter leads by status').value).toBe('any')
    expect(rowKeys()).toEqual(['acme inc::data engineer'])
    expect(host.querySelector('.duplicate-filter-banner')!.textContent).toContain(
      'Showing leads skipped as a duplicate of Data Engineer.',
    )
    expect(scrollToLeadRow).toHaveBeenCalledWith('acme inc::data engineer')
    expect(rows()[0].querySelector('.priority-row')!.className).toContain('lead-highlight')

    await click(button(host, 'Clear'))
    expect(host.querySelector('.duplicate-filter-banner')).toBeNull()
    expect(rowKeys()).toEqual(['acme inc::data engineer', 'orphan::copy'])
  })

  it('jumps from a duplicate back to the lead it duplicates', async () => {
    await start()
    await choose(select('Filter leads by section'), 'duplicates_skipped')
    await click(button(rowFor('Acme Inc'), 'Duplicate of Data Engineer @ Acme'))
    expect(select('Filter leads by section').value).toBe('all')
    expect(select('Filter leads by status').value).toBe('active')
    expect(scrollToLeadRow).toHaveBeenCalledWith('acme::data engineer')
    expect(host.querySelector(`#${leadAnchorId('acme::data engineer')} .priority-row`)!.className).toContain('lead-highlight')
  })

  it('says so when the original lead is no longer tracked', async () => {
    await start()
    await choose(select('Filter leads by section'), 'duplicates_skipped')
    await click(button(rowFor('Orphan'), 'Duplicate of Gone'))
    expect(problem()).toContain('That lead is no longer tracked in this dashboard at all')
    expect(select('Filter leads by section').value).toBe('duplicates_skipped')
    expect(scrollToLeadRow).not.toHaveBeenCalled()
  })
})

describe('App: links to a lead', () => {
  it('opens on the lead named in the address when the page loads', async () => {
    await goTo(`${OFFICE_URL}#${leadAnchorId('initech::platform engineer')}`)
    await start()
    expect(scrollToLeadRow).toHaveBeenCalledWith('initech::platform engineer')
    expect(rowFor('Initech').querySelector('.priority-row')!.className).toContain('lead-highlight')
    // A later background refresh does not jump there again.
    served = regenerated('2026-11-05T10:05:30.000Z')
    await advance(60_000)
    expect(scrollToLeadRow).toHaveBeenCalledTimes(1)
  })

  it('opens on All work, with the address cleaned, when a reload names a closed lead', async () => {
    await goTo(`${OFFICE_URL}?x=1#${leadAnchorId('umbrella::analyst')}`)
    await start()
    expect(window.location.hash).toBe('')
    expect(window.location.search).toBe('?x=1')
    expect(select('Filter leads by section').value).toBe('all')
    expect(scrollToLeadRow).not.toHaveBeenCalled()
  })

  it('ignores an address that names no lead on the page', async () => {
    await goTo(`${OFFICE_URL}#lead-nobody--nothing`)
    await start()
    expect(scrollToLeadRow).not.toHaveBeenCalled()
    expect(rows()).toHaveLength(4)
  })

  it('follows a lead link clicked later, into Closed when that is where the lead is', async () => {
    await start()
    const go = (hash: string) => goTo(`${OFFICE_URL}${hash}`)
    await go('#somewhere-else')
    await go('#lead-nobody--nothing')
    expect(scrollToLeadRow).not.toHaveBeenCalled()

    await go(`#${leadAnchorId('umbrella::analyst')}`)
    expect(select('Filter leads by section').value).toBe('archived')
    expect(select('Filter leads by status').value).toBe('skipped')
    expect(scrollToLeadRow).toHaveBeenCalledWith('umbrella::analyst')
    expect(rowFor('Umbrella').querySelector('.priority-row')!.className).toContain('lead-highlight')
  })

  it('offers matches hidden by the filters while searching, and jumps to one', async () => {
    await start()
    await type(host.querySelector<HTMLInputElement>('.contact-priority .archive-search')!, 'umbrella')
    expect(host.querySelector('.global-search-empty')!.textContent).toBe('1 match hidden by the current filters')
    await click(host.querySelector('.global-search-result')!)
    expect(select('Filter leads by section').value).toBe('archived')
    expect(select('Filter leads by status').value).toBe('skipped')
    expect(rowKeys()).toContain('umbrella::analyst')
    expect(scrollToLeadRow).toHaveBeenCalledWith('umbrella::analyst')
  })
})

describe('App: the rest of the page', () => {
  it('switches between the task list and Conversations', async () => {
    await start(standard({ clarify: [clarifyItem({ draftReply: 'Hi Pat,' })] }))
    const tasks = button(host, 'Task priority')
    const conversations = button(host, 'Conversations')
    expect(tasks.getAttribute('aria-pressed')).toBe('true')
    await click(conversations)
    expect(conversations.getAttribute('aria-pressed')).toBe('true')
    expect(host.querySelector('section[aria-label="Conversations"] h2')!.textContent).toBe('Conversations')
    expect(host.querySelector('section[aria-label="Task priority"]')).toBeNull()
    expect(fetchUrls()).toContain('/api/conversations')
    await click(tasks)
    expect(host.querySelector('section[aria-label="Task priority"]')).not.toBeNull()
    expect(host.querySelector('section[aria-label="Conversations"]')).toBeNull()
  })

  it('opens the coverage report in its own window', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    await start()
    await click(button(host, 'Coverage report'))
    expect(open).toHaveBeenCalledWith('/coverage-report.html', 'coverage-report', 'width=1100,height=900')
  })

  it('scrolls the window and the list back to the top', async () => {
    await start()
    const windowScroll = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    const panel = host.querySelector<HTMLElement>('.contact-priority')!
    panel.scrollTo = vi.fn() as unknown as typeof panel.scrollTo
    await click(button(host, '↑ Back to top'))
    expect(windowScroll).toHaveBeenCalledWith({ top: 0, behavior: 'auto' })
    expect(panel.scrollTo).toHaveBeenCalledWith({ top: 0, behavior: 'auto' })
  })

  it('jumps to a lead found by Find JD email', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url.startsWith('/pending-actions.json')) return jsonResponse(served)
      return jsonResponse({
        query: 'initech',
        imap: [],
        imap_error: '',
        db: [
          {
            source: 'db',
            company: 'Initech',
            title: 'Platform Engineer',
            job_key: 'initech::platform engineer',
            lead_href: '#lead-initech--platform-engineer',
            subject: '',
            date: '',
            folder: '',
            snippet: '',
            from_address: '',
            contact_name: '',
            when: '',
          },
        ],
      })
    })
    await start()
    await type(host.querySelector<HTMLInputElement>('#find-mail-q')!, 'initech')
    const findMail = host.querySelector('section[aria-label="Find JD email"]')!
    await act(async () => {
      findMail.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await flush()
    await click(findButton(findMail.querySelector('.find-mail-results')!, 'Open lead')!)
    expect(scrollToLeadRow).toHaveBeenCalledWith('initech::platform engineer')
  })

  it('jumps to a lead chosen in Find lead', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url.startsWith('/pending-actions.json')) return jsonResponse(served)
      return jsonResponse({
        query: 'initech',
        error: '',
        total: 1,
        leads: [
          {
            normalized_key: 'initech::platform engineer',
            company: 'Initech',
            title: 'Platform Engineer',
            status: 'new',
            recruiter: '',
            summary: ['2026-12-01 Found'],
          },
        ],
      })
    })
    await start()
    const findLead = host.querySelector('section[aria-label="Find lead"]')!
    expect(findLead.compareDocumentPosition(host.querySelector('section[aria-label="Find JD email"]')!)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    )
    await type(host.querySelector<HTMLInputElement>('#find-lead-q')!, 'initech')
    await act(async () => {
      findLead.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await flush()
    expect(fetchMock).toHaveBeenCalledWith('/api/find-lead?q=initech', { cache: 'no-store' })
    await click(findButton(findLead, 'Open lead (new)')!)
    expect(scrollToLeadRow).toHaveBeenCalledWith('initech::platform engineer')
  })
})
