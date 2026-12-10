import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ArchivedLeadsPanel } from './ArchivedLeadsPanel'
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
import { archivedLead } from '../testing/fixtures'
import { scrollToIndex } from '../testing/virtual'
import { formatDecidedAt, leadAnchorId } from '../lib/links'
import type { GlobalSearchResult } from '../priorityQueue'
import type { ArchivedLead } from '../types'

/** What the panel told the list about its scroll box, newest render last. */
const list = vi.hoisted(() => ({ getScrollElement: null as (() => Element | null) | null }))

vi.mock('@tanstack/react-virtual', async () => {
  const virtual = await import('../testing/virtual')
  return {
    ...virtual,
    useVirtualizer: (options: Parameters<typeof virtual.useVirtualizer>[0] & { getScrollElement: () => Element | null }) => {
      list.getScrollElement = options.getScrollElement
      return virtual.useVirtualizer(options)
    },
  }
})

const UMBRELLA = archivedLead({
  companyFolderPath: 'Umbrella',
  folderPath: 'Umbrella/Analyst',
  decidedAt: '2026-10-15T12:00:00',
  matchPct: 72,
  recruiterName: 'Robin Sample',
  recruiterEmail: 'robin@umbrella.example',
  recruiterPhone: '555-0142',
})
const VANDELAY = archivedLead({
  normalizedKey: 'vandelay::importer',
  company: 'Vandelay',
  title: 'Importer',
  status: 'rejected',
  commCount: 1,
})
const SOYLENT = archivedLead({
  normalizedKey: 'soylent::chef',
  company: 'Soylent',
  title: 'Chef',
  status: 'applied',
  commCount: 0,
})
const HOOLI_KEY = 'hooli::staff engineer'
const COPY_A = archivedLead({
  normalizedKey: 'staffco::staff engineer',
  company: 'StaffCo',
  title: 'Staff Engineer (client)',
  duplicateOfKey: HOOLI_KEY,
  duplicateOfCompany: 'Hooli',
  duplicateOfTitle: 'Staff Engineer',
})
const COPY_B = archivedLead({
  normalizedKey: 'talentry::staff engineer',
  company: 'Talentry',
  title: 'Staff Software Engineer',
  duplicateOfKey: HOOLI_KEY,
  duplicateOfCompany: 'Hooli',
  duplicateOfTitle: 'Staff Engineer',
})
const ALL: ArchivedLead[] = [UMBRELLA, VANDELAY, SOYLENT, COPY_A, COPY_B]

const INDEX: GlobalSearchResult[] = [
  { normalizedKey: 'acme::data engineer', company: 'Acme', title: 'Data Engineer', tab: 'clarify' },
  { normalizedKey: 'umbrella::analyst', company: 'Umbrella', title: 'Analyst', status: 'skipped', tab: 'archived' },
]

function dataRows(host: HTMLElement): HTMLTableRowElement[] {
  return [...host.querySelectorAll<HTMLTableRowElement>('tbody tr:not([aria-hidden])')]
}

/** The company shown in each visible row, top to bottom. */
function companies(host: HTMLElement): string[] {
  return dataRows(host).map((tr) => tr.cells[0].textContent ?? '')
}

function rowFor(host: HTMLElement, key: string): HTMLTableRowElement {
  const row = host.querySelector<HTMLTableRowElement>(`#${leadAnchorId(key)}`)
  if (!row) throw new Error(`no row for ${key}`)
  return row
}

function searchBox(host: HTMLElement): HTMLInputElement {
  return host.querySelector<HTMLInputElement>('input.archive-search')!
}

function activeChips(host: HTMLElement): string[] {
  return [...host.querySelectorAll('.filter-chip.active')].map((c) => c.textContent?.trim() ?? '')
}

function banner(host: HTMLElement): string | undefined {
  return host.querySelector('.duplicate-filter-banner')?.textContent?.replace(/\s+/g, ' ').trim()
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
  vi.clearAllMocks()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('ArchivedLeadsPanel', () => {
  it('says there are no decided leads when the list is empty', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={[]} />)
    expect(host.textContent).toBe('No decided (skipped/rejected/etc.) leads on file yet.')
    expect(host.querySelector('table')).toBeNull()
  })

  it('shows one row per lead with its status in words, decision date and match', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
    expect([...host.querySelectorAll('thead th')].map((th) => th.textContent)).toEqual([
      'Company',
      'Title',
      'Status',
      'Duplicate of',
      'Decided',
      'Match %',
      'History',
    ])
    expect(companies(host)).toEqual(['Umbrella', 'Vandelay', 'Soylent', 'StaffCo', 'Talentry'])

    const umbrella = rowFor(host, 'umbrella::analyst')
    expect(umbrella.cells[1].textContent).toBe('Analyst')
    expect(umbrella.cells[2].textContent).toBe('Closed - skipped')
    expect(umbrella.cells[2].querySelector('.stage-chip')?.className).toBe('stage-chip status-skipped')
    expect(umbrella.cells[3].textContent).toBe('—')
    expect(umbrella.cells[4].textContent).toBe(formatDecidedAt('2026-10-15T12:00:00'))
    expect(umbrella.cells[5].textContent).toBe('72')

    const vandelay = rowFor(host, 'vandelay::importer')
    expect(vandelay.cells[2].textContent).toBe('Rejected')
    expect(vandelay.cells[4].textContent).toBe('—')
    expect(vandelay.cells[5].textContent).toBe('—')
    expect(rowFor(host, 'soylent::chef').cells[2].textContent).toBe('Applied')
  })

  it('shows a status it has no words for as it is stored', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={[archivedLead({ status: 'on_hold' })]} />)
    expect(rowFor(host, 'umbrella::analyst').cells[2].textContent).toBe('on_hold')
  })

  it('links the company and title to their folders on the file share', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
    const umbrella = rowFor(host, 'umbrella::analyst')
    const company = umbrella.querySelector<HTMLAnchorElement>('a.company-link')!
    expect(company.textContent).toBe('Umbrella')
    expect(company.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Umbrella')
    const title = umbrella.querySelector<HTMLAnchorElement>('a.title-link')!
    expect(title.textContent).toBe('Analyst')
    expect(title.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Umbrella/Analyst')
    // No folder on file: plain text.
    const vandelay = rowFor(host, 'vandelay::importer')
    expect(vandelay.querySelector('a.company-link')).toBeNull()
    expect(vandelay.querySelector('a.title-link')).toBeNull()
  })

  it('uses the local folder helper when the browser is on the server Mac', async () => {
    setPageUrl(SERVER_URL)
    const { host } = await mount(<ArchivedLeadsPanel leads={[UMBRELLA]} />)
    expect(host.querySelector('a.title-link')?.getAttribute('href')).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Umbrella/Analyst')}`,
    )
  })

  it('gives a dead link for a folder outside the résumé share', async () => {
    const { host } = await mount(
      <ArchivedLeadsPanel leads={[archivedLead({ companyFolderPath: '/tmp/elsewhere', folderPath: '/tmp/elsewhere/role' })]} />,
    )
    expect(host.querySelector('a.company-link')?.getAttribute('href')).toBe('#')
    expect(host.querySelector('a.title-link')?.getAttribute('href')).toBe('#')
  })

  it('offers the message history with its count, or says there are no messages', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
    const two = button(rowFor(host, 'umbrella::analyst'), 'History (2)')
    expect(two.getAttribute('href')).toBe('/api/view-comms?company=Umbrella&title=Analyst&key=umbrella%3A%3Aanalyst')
    expect(two.title).toBe('Export and open full communications ODT (2 messages)')
    expect(button(rowFor(host, 'vandelay::importer'), 'History (1)').title).toBe(
      'Export and open full communications ODT (1 message)',
    )
    const none = rowFor(host, 'soylent::chef')
    expect(none.cells[6].textContent).toContain('No messages')
    expect(none.querySelector('a[href^="/api/view-comms"]')).toBeNull()
  })

  it('asks the local API to export the history when the History link is clicked', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<ArchivedLeadsPanel leads={[UMBRELLA]} />)
    await click(button(host, 'History (2)'))
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith('/api/view-comms?company=Umbrella&title=Analyst&key=umbrella%3A%3Aanalyst', { cache: 'no-store' })
    expect(host.querySelector('.find-mail-error')).toBeNull()
  })

  it('opens Manage lead on a row with the lead’s current status', async () => {
    const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
    const row = rowFor(host, 'vandelay::importer')
    await click(button(row, 'Manage lead ▾'))
    expect(row.querySelector('.manage-lead-current')?.textContent).toBe('Current status: Rejected')
  })

  describe('search box', () => {
    it.each([
      ['company', 'vandel', ['Vandelay']],
      ['title', 'CHEF', ['Soylent']],
      ['recruiter name', 'robin sam', ['Umbrella']],
      ['recruiter email', 'robin@umbrella', ['Umbrella']],
      ['recruiter phone', '555-0142', ['Umbrella']],
      ['part of several titles', 'staff', ['StaffCo', 'Talentry']],
    ])('finds leads by %s', async (_field, query, expected) => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await type(searchBox(host), query)
      expect(companies(host)).toEqual(expected)
    })

    it('ignores spaces around the search and shows everything again when cleared', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await type(searchBox(host), '  soylent  ')
      expect(companies(host)).toEqual(['Soylent'])
      await type(searchBox(host), '')
      expect(companies(host)).toHaveLength(5)
    })

    it('says nothing matches, quoting the search', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      expect(host.querySelector('.empty-hint')).toBeNull()
      await type(searchBox(host), 'zebra')
      expect(companies(host)).toEqual([])
      expect(host.querySelector('.empty-hint')?.textContent).toBe('No archived leads match "zebra".')
    })

    it('scrolls inside the table’s own box, not the whole page', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      const box = host.querySelector('.table-scroll-virtual')
      expect(box?.querySelector('table')).not.toBeNull()
      expect(list.getScrollElement?.()).toBe(box)
    })

    it('scrolls the table back to the top when the search changes', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      const scroller = host.querySelector<HTMLElement>('.table-scroll-virtual')!
      const scrollTo = vi.fn()
      scroller.scrollTo = scrollTo
      await type(searchBox(host), 'soylent')
      expect(scrollTo).toHaveBeenCalledWith({ top: 0 })
      expect(scrollToIndex).not.toHaveBeenCalled()
    })
  })

  describe('status chips', () => {
    it('offers All plus one chip per status present, each with its count', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      expect([...host.querySelectorAll('.filter-chip')].map((c) => c.textContent?.trim())).toEqual([
        'All 5',
        'Closed - skipped 3',
        'Rejected 1',
        'Applied 1',
        'Duplicates 2',
      ])
      expect(activeChips(host)).toEqual(['All 5'])
    })

    it('has no Duplicates chip when no lead was skipped as a duplicate', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={[UMBRELLA, VANDELAY]} />)
      expect(findButton(host, 'Duplicates 0')).toBeUndefined()
      expect([...host.querySelectorAll('.filter-chip')].map((c) => c.textContent?.trim())).toEqual([
        'All 2',
        'Closed - skipped 1',
        'Rejected 1',
      ])
    })

    it('narrows the table to one status and back to all', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(button(host, 'Rejected 1'))
      expect(companies(host)).toEqual(['Vandelay'])
      expect(activeChips(host)).toEqual(['Rejected 1'])

      await click(button(host, 'Closed - skipped 3'))
      expect(companies(host)).toEqual(['Umbrella', 'StaffCo', 'Talentry'])

      await click(button(host, 'All 5'))
      expect(companies(host)).toHaveLength(5)
      expect(activeChips(host)).toEqual(['All 5'])
    })

    it('applies the search within the chosen status', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(button(host, 'Closed - skipped 3'))
      await type(searchBox(host), 'staff')
      expect(companies(host)).toEqual(['StaffCo', 'Talentry'])
      await type(searchBox(host), 'vandelay')
      expect(companies(host)).toEqual([])
    })

    it('shows every lead skipped as a duplicate under the Duplicates chip', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      const chip = button(host, 'Duplicates 2')
      expect(chip.title).toBe('Every lead skipped specifically because it duplicated another lead')
      await click(chip)
      expect(companies(host)).toEqual(['StaffCo', 'Talentry'])
      expect(activeChips(host)).toEqual(['Duplicates 2'])
    })
  })

  describe('duplicate-of links', () => {
    it('names the lead each copy duplicates', async () => {
      const { host } = await mount(
        <ArchivedLeadsPanel
          leads={[
            COPY_A,
            archivedLead({ normalizedKey: 'talentry::x', duplicateOfKey: 'initech::sre', duplicateOfCompany: 'Initech' }),
          ]}
        />,
      )
      const withTitle = rowFor(host, 'staffco::staff engineer').querySelector<HTMLButtonElement>('.duplicate-of-link')!
      expect(withTitle.textContent).toBe('Hooli — Staff Engineer')
      expect(withTitle.title).toBe('Show every lead skipped as a duplicate of Staff Engineer @ Hooli')
      // No title stored for the survivor: just the company.
      expect(rowFor(host, 'talentry::x').querySelector('.duplicate-of-link')?.textContent).toBe('Initech')
    })

    it('narrows the table to the copies of one lead and says so, until cleared', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      expect(banner(host)).toBeUndefined()
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)

      expect(companies(host)).toEqual(['StaffCo', 'Talentry'])
      expect(banner(host)).toBe('Showing 2 lead(s) skipped as a duplicate of Staff Engineer @ Hooli. Clear')
      // No status chip claims to be the active filter while this one is on.
      expect(activeChips(host)).toEqual([])

      await click(button(host, 'Clear'))
      expect(banner(host)).toBeUndefined()
      expect(companies(host)).toHaveLength(5)
      expect(activeChips(host)).toEqual(['All 5'])
    })

    it('takes priority over the search box while it is on', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)
      await type(searchBox(host), 'vandelay')
      expect(companies(host)).toEqual(['StaffCo', 'Talentry'])
    })

    it.each(['All 5', 'Rejected 1', 'Duplicates 2'])('is dropped when the %s chip is clicked', async (chip) => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)
      await click(button(host, chip))
      expect(banner(host)).toBeUndefined()
      expect(activeChips(host)).toEqual([chip])
    })

    it('names the surviving lead from its own row once its copies are gone from the list', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)
      const survivor = archivedLead({ normalizedKey: HOOLI_KEY, company: 'Hooli', title: 'Staff Engineer', status: 'applied' })
      await rerender(<ArchivedLeadsPanel leads={[VANDELAY, survivor]} />)
      expect(banner(host)).toBe('Showing 0 lead(s) skipped as a duplicate of Staff Engineer @ Hooli. Clear')
      expect(companies(host)).toEqual([])
    })

    it('falls back to the lead key when neither the copies nor the survivor are in the list', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)
      await rerender(<ArchivedLeadsPanel leads={[VANDELAY]} />)
      expect(banner(host)).toBe(`Showing 0 lead(s) skipped as a duplicate of ${HOOLI_KEY}. Clear`)
    })
  })

  describe('"N duplicates" badge', () => {
    const SURVIVOR = archivedLead({
      normalizedKey: HOOLI_KEY,
      company: 'Hooli',
      title: 'Staff Engineer',
      status: 'applied',
      duplicateCount: 2,
      duplicateKeys: ['staffco::staff engineer', 'talentry::staff engineer'],
    })

    it('links to the first copy and hands the page both keys when clicked', async () => {
      const onViewDuplicates = vi.fn()
      const { host } = await mount(<ArchivedLeadsPanel leads={[SURVIVOR, VANDELAY]} onViewDuplicates={onViewDuplicates} />)
      const badge = button(host, '2 duplicates')
      expect(badge.getAttribute('href')).toBe('#lead-staffco--staff-engineer')
      await click(badge)
      expect(onViewDuplicates).toHaveBeenCalledTimes(1)
      expect(onViewDuplicates).toHaveBeenCalledWith(HOOLI_KEY, 'staffco::staff engineer')
      // Only the lead that has copies gets a badge.
      expect(host.querySelectorAll('.dup-badge')).toHaveLength(1)
    })

    it('is left out when the page gives it nowhere to jump', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={[SURVIVOR]} />)
      expect(host.querySelector('.dup-badge')).toBeNull()
    })
  })

  describe('jumping to a lead', () => {
    it('marks the lead’s row and scrolls it to the middle of the table', async () => {
      const { host } = await mount(<ArchivedLeadsPanel leads={ALL} highlightKey="soylent::chef" />)
      expect(scrollToIndex).toHaveBeenLastCalledWith(2, { align: 'center' })
      expect(rowFor(host, 'soylent::chef').className).toBe('lead-highlight')
      expect(host.querySelectorAll('tr.lead-highlight')).toHaveLength(1)
    })

    it('drops a search and status filter that would hide the lead', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(button(host, 'Rejected 1'))
      await type(searchBox(host), 'vandelay')
      expect(companies(host)).toEqual(['Vandelay'])

      await rerender(<ArchivedLeadsPanel leads={ALL} highlightKey="talentry::staff engineer" />)
      expect(searchBox(host).value).toBe('')
      expect(activeChips(host)).toEqual(['All 5'])
      expect(companies(host)).toHaveLength(5)
      expect(scrollToIndex).toHaveBeenLastCalledWith(4, { align: 'center' })
      expect(rowFor(host, 'talentry::staff engineer').className).toBe('lead-highlight')
    })

    it('drops a duplicate-of filter that would hide the lead', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await click(rowFor(host, 'staffco::staff engineer').querySelector('.duplicate-of-link')!)
      await rerender(<ArchivedLeadsPanel leads={ALL} highlightKey="umbrella::analyst" />)
      expect(banner(host)).toBeUndefined()
      expect(scrollToIndex).toHaveBeenLastCalledWith(0, { align: 'center' })
    })

    it('leaves the search alone when the lead is not in this list', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} />)
      await type(searchBox(host), 'vandelay')
      await rerender(<ArchivedLeadsPanel leads={ALL} highlightKey="acme::data engineer" />)
      expect(searchBox(host).value).toBe('vandelay')
      expect(companies(host)).toEqual(['Vandelay'])
      expect(scrollToIndex).not.toHaveBeenCalled()
      expect(host.querySelector('tr.lead-highlight')).toBeNull()
    })
  })

  describe('all-tabs search', () => {
    it('is offered only when the page wires up both the jump and the toggle', async () => {
      const { host, rerender } = await mount(<ArchivedLeadsPanel leads={ALL} searchIndex={INDEX} />)
      expect(host.querySelector('.all-tabs-toggle')).toBeNull()
      await rerender(<ArchivedLeadsPanel leads={ALL} searchIndex={INDEX} onJumpToResult={() => {}} />)
      expect(host.querySelector('.all-tabs-toggle')).toBeNull()
      await rerender(
        <ArchivedLeadsPanel leads={ALL} searchIndex={INDEX} onJumpToResult={() => {}} onAllTabsSearchChange={() => {}} />,
      )
      expect(host.querySelector('.all-tabs-toggle')?.textContent).toBe('All tabs')
    })

    it('tells the page when the All tabs box is ticked', async () => {
      const onAllTabsSearchChange = vi.fn()
      const { host } = await mount(
        <ArchivedLeadsPanel leads={ALL} onJumpToResult={() => {}} onAllTabsSearchChange={onAllTabsSearchChange} />,
      )
      await click(host.querySelector('.all-tabs-toggle input')!)
      expect(onAllTabsSearchChange).toHaveBeenCalledWith(true)
    })

    it('lists matches from other tabs for the typed search and jumps to the one clicked', async () => {
      const onJumpToResult = vi.fn()
      const { host } = await mount(
        <ArchivedLeadsPanel
          leads={ALL}
          searchIndex={INDEX}
          onJumpToResult={onJumpToResult}
          allTabsSearch
          onAllTabsSearchChange={() => {}}
        />,
      )
      expect(host.querySelector('.global-search-results')).toBeNull()
      await type(searchBox(host), 'acme')
      // Nothing in this tab, but the lead exists in Clarify.
      expect(companies(host)).toEqual([])
      const hit = host.querySelector('button.global-search-result')!
      expect(hit.textContent).toBe('Data Engineer @ AcmeClarify')
      await click(hit)
      expect(onJumpToResult).toHaveBeenCalledWith(INDEX[0])
    })

    it('has nothing to search across tabs when the page passes no index', async () => {
      const { host } = await mount(
        <ArchivedLeadsPanel leads={ALL} onJumpToResult={() => {}} allTabsSearch onAllTabsSearchChange={() => {}} />,
      )
      await type(searchBox(host), 'umbrella')
      expect(host.querySelector('.global-search-empty')?.textContent).toBe('No matches anywhere for "umbrella".')
    })
  })
})
