import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DecideApplyStage } from './DecideApplyStage'
import {
  OFFICE_URL,
  SERVER_URL,
  button,
  cleanup,
  click,
  findButton,
  jsonResponse,
  mount,
  setPageUrl,
  type,
} from '../testing/dom'
import { decideLead, payload } from '../testing/fixtures'
import { scrollToIndex } from '../testing/virtual'
import { leadAnchorId } from '../lib/links'
import type { GlobalSearchResult } from '../priorityQueue'
import type { DecideLead, WorkflowPayload } from '../types'

/** Set to [from, to) to make the stand-in list render only that slice of rows,
 * the way the real one renders only what is scrolled into view. */
const visible = vi.hoisted(() => ({
  range: null as [number, number] | null,
  /** What each table told its list about its scroll box, in render order. */
  scrollBoxes: [] as (() => Element | null)[],
}))

vi.mock('@tanstack/react-virtual', async () => {
  const virtual = await import('../testing/virtual')
  return {
    ...virtual,
    useVirtualizer: (options: Parameters<typeof virtual.useVirtualizer>[0] & { getScrollElement: () => Element | null }) => {
      visible.scrollBoxes.push(options.getScrollElement)
      const list = virtual.useVirtualizer(options)
      const range = visible.range
      if (!range) return list
      return { ...list, getVirtualItems: () => list.getVirtualItems().slice(range[0], range[1]) }
    },
  }
})

type DecideData = WorkflowPayload['stages']['decideApply']

function data(over: Partial<DecideData> = {}): DecideData {
  return payload({ decideApply: over }).stages.decideApply
}

const HOOLI = decideLead({
  matchPct: 88,
  applyUrl: 'https://jobs.hooli.example/staff-engineer',
  companyFolderPath: 'Hooli',
  folderPath: 'Hooli/Staff Engineer',
  nextAction: 'Submit the application.',
  actionHint: 'An older hint.',
})
const ACME = decideLead({
  normalizedKey: 'acme::data engineer',
  company: 'Acme',
  title: 'Data Engineer',
  ageDays: 3,
  matchPct: 74,
  actionHint: 'Read the full review first.',
  resumeRequested: true,
  recruiterName: 'Pat Example',
  recruiterEmail: 'pat@acme.example',
  recruiterPhone: '555-0101',
})
const GLOBEX = decideLead({ normalizedKey: 'globex::ml engineer', company: 'Globex', title: 'ML Engineer', ageDays: 12 })
const INITECH = decideLead({ normalizedKey: 'initech::sre', company: 'Initech', title: 'SRE', matchPct: 71 })
const UMBRELLA = decideLead({ normalizedKey: 'umbrella::analyst', company: 'Umbrella', title: 'Analyst' })
const VANDELAY = decideLead({ normalizedKey: 'vandelay::importer', company: 'Vandelay', title: 'Importer' })

const FULL = data({
  readyToApply: [HOOLI],
  needsDecision: [ACME, GLOBEX],
  needsDecisionForced: [INITECH],
  awaitingLlmReview: [UMBRELLA],
  jdUnresolved: [VANDELAY],
})

const INDEX: GlobalSearchResult[] = [
  { normalizedKey: 'soylent::chef', company: 'Soylent', title: 'Chef', status: 'skipped', tab: 'archived' },
]

function sections(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll<HTMLElement>('section.subtable')]
}

function squash(el: Element | null | undefined): string {
  return el?.textContent?.replace(/\s+/g, ' ').trim() ?? ''
}

/** Each table's heading with its count, e.g. "Needs your decision 2". */
function headings(host: HTMLElement): string[] {
  return sections(host).map((s) => squash(s.querySelector('h3')))
}

function section(host: HTMLElement, title: string): HTMLElement {
  const found = sections(host).find((s) => squash(s.querySelector('h3')).startsWith(title))
  if (!found) throw new Error(`no "${title}" table`)
  return found
}

function dataRows(root: ParentNode): HTMLTableRowElement[] {
  return [...root.querySelectorAll<HTMLTableRowElement>('tbody tr:not([aria-hidden])')]
}

function spacers(root: ParentNode): HTMLTableRowElement[] {
  return [...root.querySelectorAll<HTMLTableRowElement>('tbody tr[aria-hidden]')]
}

/** Lead keys of the visible rows across every table, top to bottom. */
function keys(root: ParentNode): string[] {
  return dataRows(root).map((tr) => tr.dataset.leadKey ?? '')
}

function rowFor(host: HTMLElement, key: string): HTMLTableRowElement {
  const row = host.querySelector<HTMLTableRowElement>(`#${leadAnchorId(key)}`)
  if (!row) throw new Error(`no row for ${key}`)
  return row
}

function searchBox(host: HTMLElement): HTMLInputElement {
  return host.querySelector<HTMLInputElement>('input.archive-search')!
}

function manyLeads(count: number): DecideLead[] {
  return Array.from({ length: count }, (_, i) =>
    decideLead({ normalizedKey: `acme::role ${i}`, company: 'Acme', title: `Role ${i}` }),
  )
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
  visible.range = null
  visible.scrollBoxes = []
  vi.clearAllMocks()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('DecideApplyStage', () => {
  it('says there is no decide/apply work when every list is empty', async () => {
    const { host } = await mount(<DecideApplyStage data={data()} />)
    expect(host.textContent).toBe('No decide/apply work in the funnel right now.')
    expect(searchBox(host)).toBeNull()
  })

  it('shows one table per group of leads, in funnel order, with a count each', async () => {
    const { host } = await mount(<DecideApplyStage data={FULL} />)
    expect(headings(host)).toEqual([
      'Ready to apply 1',
      'Needs your decision 2',
      'Needs decision (forced package) 1',
      'Awaiting full-LLM-review 1',
      'JD unresolved 1',
    ])
    expect(keys(host)).toEqual([
      'hooli::staff engineer',
      'acme::data engineer',
      'globex::ml engineer',
      'initech::sre',
      'umbrella::analyst',
      'vandelay::importer',
    ])
    expect(squash(host.querySelector('.hint-line'))).toMatch(/^Decide\/apply is where you read the reviews/)
  })

  it('leaves out the tables that have no leads', async () => {
    const { host } = await mount(<DecideApplyStage data={data({ needsDecision: [ACME], jdUnresolved: [VANDELAY] })} />)
    expect(headings(host)).toEqual(['Needs your decision 1', 'JD unresolved 1'])
  })

  it('shows each lead’s match, age and what to do next', async () => {
    const { host } = await mount(<DecideApplyStage data={FULL} />)
    const acme = rowFor(host, 'acme::data engineer')
    expect(acme.cells[0].textContent).toBe('AcmeRecruiter asked for résumé')
    expect(acme.querySelector('.resume-ask-flag')?.textContent).toBe('Recruiter asked for résumé')
    expect(acme.cells[1].textContent).toBe('Data Engineer')
    expect(acme.cells[2].textContent).toBe('74')
    expect(acme.cells[3].textContent).toBe('3d')
    expect(acme.querySelector('.decide-actions > span')?.textContent).toBe('Read the full review first.')

    const globex = rowFor(host, 'globex::ml engineer')
    expect(globex.cells[0].textContent).toBe('Globex')
    expect(globex.querySelector('.resume-ask-flag')).toBeNull()
    expect(globex.cells[2].textContent).toBe('—')
    expect(globex.cells[3].textContent).toBe('12d')
    expect(globex.querySelector('.decide-actions > span')?.textContent).toBe('Review reviews → pursue or skip')

    // The next action wins over the older hint.
    expect(rowFor(host, 'hooli::staff engineer').querySelector('.decide-actions > span')?.textContent).toBe(
      'Submit the application.',
    )
  })

  it('gives only the Ready to apply table an Apply column, linking to the posting', async () => {
    const noLink = decideLead({ normalizedKey: 'soylent::chef', company: 'Soylent', title: 'Chef' })
    const { host } = await mount(
      <DecideApplyStage data={data({ readyToApply: [HOOLI, noLink], needsDecision: [ACME] })} />,
    )
    const ready = section(host, 'Ready to apply')
    expect([...ready.querySelectorAll('thead th')].map((th) => th.textContent)).toEqual([
      'Company',
      'Title',
      'Match %',
      'Age',
      'YOUR ACTION',
      'Apply',
    ])
    const apply = button(rowFor(host, 'hooli::staff engineer'), 'Apply') as HTMLAnchorElement
    expect(apply.getAttribute('href')).toBe('https://jobs.hooli.example/staff-engineer')
    expect(apply.target).toBe('_blank')
    expect(rowFor(host, 'soylent::chef').cells[5].textContent).toBe('No link')

    const decide = section(host, 'Needs your decision')
    expect([...decide.querySelectorAll('thead th')].map((th) => th.textContent)).toEqual([
      'Company',
      'Title',
      'Match %',
      'Age',
      'YOUR ACTION',
    ])
    expect(rowFor(host, 'acme::data engineer').cells).toHaveLength(5)
  })

  it('links the company and title to their folders on the file share', async () => {
    const { host } = await mount(<DecideApplyStage data={FULL} />)
    const hooli = rowFor(host, 'hooli::staff engineer')
    const company = hooli.querySelector<HTMLAnchorElement>('a.company-link')!
    expect(company.textContent).toBe('Hooli')
    expect(company.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Hooli')
    const title = hooli.querySelector<HTMLAnchorElement>('a.title-link')!
    expect(title.textContent).toBe('Staff Engineer')
    expect(title.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Hooli/Staff%20Engineer')
    const acme = rowFor(host, 'acme::data engineer')
    expect(acme.querySelector('a.company-link')).toBeNull()
    expect(acme.querySelector('a.title-link')).toBeNull()
  })

  it('uses the local folder helper on the server Mac, and a dead link for a folder outside the share', async () => {
    setPageUrl(SERVER_URL)
    const outside = decideLead({
      normalizedKey: 'odd::role',
      companyFolderPath: '/tmp/elsewhere',
      folderPath: '/tmp/elsewhere/role',
    })
    const { host } = await mount(<DecideApplyStage data={data({ readyToApply: [HOOLI, outside] })} />)
    expect(rowFor(host, 'hooli::staff engineer').querySelector('a.title-link')?.getAttribute('href')).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Hooli/Staff Engineer')}`,
    )
    const odd = rowFor(host, 'odd::role')
    expect(odd.querySelector('a.company-link')?.getAttribute('href')).toBe('#')
    expect(odd.querySelector('a.title-link')?.getAttribute('href')).toBe('#')
  })

  it('offers the message history for a lead and asks the local API for it when clicked', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<DecideApplyStage data={FULL} />)
    const history = button(rowFor(host, 'acme::data engineer'), 'History')
    expect(history.getAttribute('href')).toBe('/api/view-comms?company=Acme&title=Data%20Engineer&key=acme%3A%3Adata%20engineer')
    await click(history)
    expect(fetchMock).toHaveBeenCalledWith('/api/view-comms?company=Acme&title=Data%20Engineer&key=acme%3A%3Adata%20engineer', { cache: 'no-store' })
  })

  it('has no History link for a lead with no company or title', async () => {
    const nameless = decideLead({ normalizedKey: 'unknown::role', company: '', title: 'Role' })
    const untitled = decideLead({ normalizedKey: 'acme::unknown', company: 'Acme', title: '' })
    const { host } = await mount(<DecideApplyStage data={data({ jdUnresolved: [nameless, untitled] })} />)
    expect(findButton(host, 'History')).toBeUndefined()
    // Manage lead is still there.
    expect(host.querySelectorAll('.manage-lead')).toHaveLength(2)
  })

  it('opens Manage lead on a row with an Apply link for the chosen status', async () => {
    const { host } = await mount(<DecideApplyStage data={FULL} />)
    const row = rowFor(host, 'globex::ml engineer')
    await click(button(row, 'Manage lead ▾'))
    expect(row.querySelector('.manage-lead-form h4')?.textContent).toBe('Manage Lead')
    expect(findButton(row, 'Manage lead ▲')).toBeDefined()
  })

  describe('"N duplicates" badge', () => {
    const WITH_COPIES = decideLead({
      normalizedKey: 'hooli::staff engineer',
      duplicateCount: 1,
      duplicateKeys: ['staffco::staff engineer'],
    })

    it('links to the first copy and hands the page both keys when clicked', async () => {
      const onViewDuplicates = vi.fn()
      const { host } = await mount(
        <DecideApplyStage data={data({ needsDecision: [WITH_COPIES, ACME] })} onViewDuplicates={onViewDuplicates} />,
      )
      const badge = button(host, '1 duplicate')
      expect(badge.getAttribute('href')).toBe('#lead-staffco--staff-engineer')
      await click(badge)
      expect(onViewDuplicates).toHaveBeenCalledTimes(1)
      expect(onViewDuplicates).toHaveBeenCalledWith('hooli::staff engineer', 'staffco::staff engineer')
      expect(host.querySelectorAll('.dup-badge')).toHaveLength(1)
    })

    it('is left out when the page gives it nowhere to jump', async () => {
      const { host } = await mount(<DecideApplyStage data={data({ needsDecision: [WITH_COPIES] })} />)
      expect(host.querySelector('.dup-badge')).toBeNull()
    })
  })

  describe('search box', () => {
    it.each([
      ['company', 'globex', ['globex::ml engineer']],
      ['title', 'ANALYST', ['umbrella::analyst']],
      ['recruiter name', 'pat exam', ['acme::data engineer']],
      ['recruiter email', 'pat@acme', ['acme::data engineer']],
      ['recruiter phone', '555-0101', ['acme::data engineer']],
      ['a word in several tables', 'engineer', ['hooli::staff engineer', 'acme::data engineer', 'globex::ml engineer']],
    ])('finds leads by %s across every table', async (_field, query, expected) => {
      const { host } = await mount(<DecideApplyStage data={FULL} />)
      await type(searchBox(host), query)
      expect(keys(host)).toEqual(expected)
    })

    it('recounts each table and hides the ones left empty', async () => {
      const { host } = await mount(<DecideApplyStage data={FULL} />)
      await type(searchBox(host), '  engineer ')
      expect(headings(host)).toEqual(['Ready to apply 1', 'Needs your decision 2'])
      await type(searchBox(host), 'acme')
      expect(headings(host)).toEqual(['Needs your decision 1'])
      await type(searchBox(host), '')
      expect(headings(host)).toHaveLength(5)
    })

    it('says nothing matches, quoting the search', async () => {
      const { host } = await mount(<DecideApplyStage data={FULL} />)
      await type(searchBox(host), 'zebra')
      expect(sections(host)).toHaveLength(0)
      expect(host.querySelector('.empty-hint')?.textContent).toBe('No decide/apply leads match "zebra".')
    })
  })

  describe('jumping to a lead', () => {
    it('marks the lead’s row and scrolls its own table to it', async () => {
      const { host } = await mount(<DecideApplyStage data={FULL} highlightKey="globex::ml engineer" />)
      // Second row of "Needs your decision"; the other four tables do not scroll.
      expect(scrollToIndex).toHaveBeenCalledTimes(1)
      expect(scrollToIndex).toHaveBeenCalledWith(1, { align: 'center' })
      expect(rowFor(host, 'globex::ml engineer').className).toBe('lead-highlight')
      expect(host.querySelectorAll('tr.lead-highlight')).toHaveLength(1)
    })

    it('clears a search that would hide the lead', async () => {
      const { host, rerender } = await mount(<DecideApplyStage data={FULL} />)
      await type(searchBox(host), 'hooli')
      expect(keys(host)).toEqual(['hooli::staff engineer'])

      await rerender(<DecideApplyStage data={FULL} highlightKey="vandelay::importer" />)
      expect(searchBox(host).value).toBe('')
      expect(keys(host)).toHaveLength(6)
      expect(rowFor(host, 'vandelay::importer').className).toBe('lead-highlight')
    })

    it('leaves the search alone when the lead is not in this tab', async () => {
      const { host, rerender } = await mount(<DecideApplyStage data={FULL} />)
      await type(searchBox(host), 'hooli')
      await rerender(<DecideApplyStage data={FULL} highlightKey="soylent::chef" />)
      expect(searchBox(host).value).toBe('hooli')
      expect(keys(host)).toEqual(['hooli::staff engineer'])
      expect(scrollToIndex).not.toHaveBeenCalled()
      expect(host.querySelector('tr.lead-highlight')).toBeNull()
    })
  })

  describe('long tables', () => {
    it('draws only the rows in view, with spacer rows holding the place of the rest', async () => {
      visible.range = [2, 5]
      const { host } = await mount(
        <DecideApplyStage data={data({ readyToApply: manyLeads(8), needsDecision: manyLeads(6).reverse() })} />,
      )
      const ready = section(host, 'Ready to apply')
      expect(squash(ready.querySelector('h3'))).toBe('Ready to apply 8')
      expect(keys(ready)).toEqual(['acme::role 2', 'acme::role 3', 'acme::role 4'])
      expect(dataRows(ready).map((tr) => tr.dataset.index)).toEqual(['2', '3', '4'])
      // Two 46px rows above the window, three below; the spacer spans all six columns.
      const [above, below] = spacers(ready)
      expect(above.style.height).toBe('92px')
      expect(below.style.height).toBe('138px')
      expect(above.cells[0].colSpan).toBe(6)
      expect(below.cells[0].colSpan).toBe(6)
      expect(ready.querySelector('tbody')?.firstElementChild).toBe(above)
      expect(ready.querySelector('tbody')?.lastElementChild).toBe(below)

      const decide = section(host, 'Needs your decision')
      const [decideAbove, decideBelow] = spacers(decide)
      expect(decideAbove.style.height).toBe('92px')
      expect(decideBelow.style.height).toBe('46px')
      expect(decideAbove.cells[0].colSpan).toBe(5)
      expect(decideBelow.cells[0].colSpan).toBe(5)
    })

    it('scrolls each table inside its own box', async () => {
      const { host } = await mount(<DecideApplyStage data={data({ readyToApply: [HOOLI], needsDecision: [ACME] })} />)
      const boxes = [...host.querySelectorAll('.table-scroll-virtual')]
      expect(boxes).toHaveLength(2)
      const told = new Set(visible.scrollBoxes.map((get) => get()))
      told.delete(null)
      expect([...told]).toEqual(boxes)
    })

    it('shows the heading and count, and no spacers, before any row has been drawn', async () => {
      visible.range = [0, 0]
      const { host } = await mount(<DecideApplyStage data={data({ needsDecision: manyLeads(4) })} />)
      expect(headings(host)).toEqual(['Needs your decision 4'])
      expect(keys(host)).toEqual([])
      expect(spacers(host)).toHaveLength(0)
    })

    it('needs no spacer rows when every row is drawn', async () => {
      const { host } = await mount(<DecideApplyStage data={data({ readyToApply: manyLeads(8) })} />)
      expect(keys(host)).toHaveLength(8)
      expect(spacers(host)).toHaveLength(0)
    })
  })

  describe('all-tabs search', () => {
    it('is offered only when the page wires up both the jump and the toggle', async () => {
      const { host, rerender } = await mount(<DecideApplyStage data={FULL} onJumpToResult={() => {}} />)
      expect(host.querySelector('.all-tabs-toggle')).toBeNull()
      await rerender(<DecideApplyStage data={FULL} onJumpToResult={() => {}} onAllTabsSearchChange={() => {}} />)
      expect(host.querySelector('.all-tabs-toggle')?.textContent).toBe('All tabs')
    })

    it('tells the page when the All tabs box is ticked', async () => {
      const onAllTabsSearchChange = vi.fn()
      const { host } = await mount(
        <DecideApplyStage data={FULL} onJumpToResult={() => {}} onAllTabsSearchChange={onAllTabsSearchChange} />,
      )
      await click(host.querySelector('.all-tabs-toggle input')!)
      expect(onAllTabsSearchChange).toHaveBeenCalledWith(true)
    })

    it('lists matches from other tabs for the typed search and jumps to the one clicked', async () => {
      const onJumpToResult = vi.fn()
      const { host } = await mount(
        <DecideApplyStage
          data={FULL}
          searchIndex={INDEX}
          onJumpToResult={onJumpToResult}
          allTabsSearch
          onAllTabsSearchChange={() => {}}
        />,
      )
      await type(searchBox(host), 'soylent')
      expect(host.querySelector('.empty-hint')?.textContent).toBe('No decide/apply leads match "soylent".')
      const hit = host.querySelector('button.global-search-result')!
      expect(hit.querySelector('.global-search-result-main')?.textContent).toBe('Chef @ Soylent')
      expect(hit.querySelector('.global-search-result-meta')?.textContent).toBe('Archived / decided · Closed - skipped')
      await click(hit)
      expect(onJumpToResult).toHaveBeenCalledWith(INDEX[0])
    })

    it('has nothing to search across tabs when the page passes no index', async () => {
      const { host } = await mount(
        <DecideApplyStage data={FULL} onJumpToResult={() => {}} allTabsSearch onAllTabsSearchChange={() => {}} />,
      )
      await type(searchBox(host), 'hooli')
      expect(host.querySelector('.global-search-empty')?.textContent).toBe('No matches anywhere for "hooli".')
    })
  })
})
