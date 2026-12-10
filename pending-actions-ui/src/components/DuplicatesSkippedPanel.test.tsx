import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DuplicatesSkippedPanel } from './DuplicatesSkippedPanel'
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
import { formatDecidedAt, leadAnchorId } from '../lib/links'
import type { GlobalSearchResult } from '../priorityQueue'
import type { ArchivedLead } from '../types'

const HOOLI_KEY = 'hooli::staff engineer'
const INITECH_KEY = 'initech::platform engineer'

function copyOfHooli(over: Partial<ArchivedLead>): ArchivedLead {
  return archivedLead({
    duplicateOfKey: HOOLI_KEY,
    duplicateOfCompany: 'Hooli',
    duplicateOfTitle: 'Staff Engineer',
    ...over,
  })
}

const STAFFCO = copyOfHooli({
  normalizedKey: 'staffco::staff engineer',
  company: 'StaffCo',
  title: 'Staff Engineer (client)',
  decidedAt: '2026-10-01T09:00:00',
  companyFolderPath: 'StaffCo',
  folderPath: 'StaffCo/Staff Engineer (client)',
  recruiterName: 'Robin Sample',
  recruiterEmail: 'robin@staffco.example',
  recruiterPhone: '555-0142',
})
const TALENTRY = copyOfHooli({
  normalizedKey: 'talentry::staff engineer',
  company: 'Talentry',
  title: 'Staff Software Engineer',
  decidedAt: '2026-10-20T09:00:00',
  commCount: 1,
})
const RECRUITCO = archivedLead({
  normalizedKey: 'recruitco::platform engineer',
  company: 'RecruitCo',
  title: 'Platform Engineer (contract)',
  decidedAt: '2026-11-02T09:00:00',
  commCount: 0,
  duplicateOfKey: INITECH_KEY,
  duplicateOfCompany: 'Initech',
  duplicateOfTitle: 'Platform Engineer',
})
/** Archived but not a duplicate of anything: never shown on this tab. */
const PLAIN = archivedLead({ normalizedKey: 'vandelay::importer', company: 'Vandelay', title: 'Importer' })
const ALL: ArchivedLead[] = [PLAIN, STAFFCO, TALENTRY, RECRUITCO]

const INDEX: GlobalSearchResult[] = [
  { normalizedKey: 'acme::data engineer', company: 'Acme', title: 'Data Engineer', tab: 'clarify' },
]

function groups(host: HTMLElement): HTMLDetailsElement[] {
  return [...host.querySelectorAll<HTMLDetailsElement>('details.dup-group')]
}

function squash(el: Element | null | undefined): string {
  return el?.textContent?.replace(/\s+/g, ' ').trim() ?? ''
}

/** "Title @ Company" of each folder, top to bottom. */
function groupTitles(host: HTMLElement): string[] {
  return groups(host).map((g) => squash(g.querySelector('.dup-group-title')))
}

function rowFor(host: HTMLElement, key: string): HTMLTableRowElement {
  const row = host.querySelector<HTMLTableRowElement>(`#${leadAnchorId(key)}`)
  if (!row) throw new Error(`no row for ${key}`)
  return row
}

function searchBox(host: HTMLElement): HTMLInputElement {
  return host.querySelector<HTMLInputElement>('input.archive-search')!
}

/** Click and report whether the page stopped the browser's own handling. */
async function clickPrevented(el: Element): Promise<boolean> {
  const event = new MouseEvent('click', { bubbles: true, cancelable: true })
  await act(async () => {
    el.dispatchEvent(event)
  })
  return event.defaultPrevented
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('DuplicatesSkippedPanel', () => {
  it('says no duplicates are linked yet when no lead duplicates another', async () => {
    const { host } = await mount(<DuplicatesSkippedPanel leads={[PLAIN]} />)
    expect(squash(host)).toBe(
      'No duplicate leads linked yet — see store.mark_duplicate() / list_leads.py --mark-duplicate-of.',
    )
    expect(groups(host)).toHaveLength(0)
  })

  it('groups the copies under the lead they duplicate, newest skip first, with a count each', async () => {
    const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
    expect(groupTitles(host)).toEqual(['Platform Engineer @ Initech', 'Staff Engineer @ Hooli'])
    expect(groups(host).map((g) => g.querySelector('.pill')?.textContent)).toEqual(['1', '2'])
    expect(squash(host.querySelector('.hint-line'))).toMatch(/^3 lead\(s\) skipped as a duplicate of another/)
    expect(host.textContent).not.toContain('Vandelay')

    const hooliRows = [...groups(host)[1].querySelectorAll('tbody tr')].map((tr) => tr.id)
    expect(hooliRows).toEqual([leadAnchorId('staffco::staff engineer'), leadAnchorId('talentry::staff engineer')])
  })

  it('orders a folder by its most recent skip even when an older copy comes later in the data', async () => {
    const older = copyOfHooli({ normalizedKey: 'oldco::staff engineer', company: 'OldCo', decidedAt: '2026-09-01T09:00:00' })
    const { host } = await mount(
      <DuplicatesSkippedPanel
        leads={[copyOfHooli({ normalizedKey: 'newco::staff engineer', company: 'NewCo', decidedAt: '2026-11-30T09:00:00' }), RECRUITCO, older]}
      />,
    )
    expect(groupTitles(host)).toEqual(['Staff Engineer @ Hooli', 'Platform Engineer @ Initech'])
  })

  it('labels a folder whose surviving lead has no stored name, and sorts undated folders last', async () => {
    const { host } = await mount(
      <DuplicatesSkippedPanel
        leads={[archivedLead({ normalizedKey: 'mystery::copy', duplicateOfKey: 'gone::lead', decidedAt: undefined }), RECRUITCO]}
      />,
    )
    expect(groupTitles(host)).toEqual(['Platform Engineer @ Initech', '(unknown title) @ (unknown company)'])
    expect(rowFor(host, 'mystery::copy').cells[3].textContent).toBe('—')
  })

  it('shows each copy with its status, skip date and message history', async () => {
    const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
    const group = groups(host)[1]
    expect([...group.querySelectorAll('thead th')].map((th) => th.textContent)).toEqual([
      'Company',
      'Title',
      'Status',
      'Skipped',
      'Duplicate of',
      'History',
    ])
    const staffco = rowFor(host, 'staffco::staff engineer')
    expect(staffco.cells[0].textContent).toBe('StaffCo')
    expect(staffco.cells[1].textContent).toBe('Staff Engineer (client)')
    expect(staffco.cells[2].textContent).toBe('skipped')
    expect(staffco.cells[2].querySelector('.stage-chip')?.className).toBe('stage-chip status-skipped')
    expect(staffco.cells[3].textContent).toBe(formatDecidedAt('2026-10-01T09:00:00'))
    expect(staffco.cells[4].textContent).toBe('Hooli — Staff Engineer')

    const history = button(staffco, 'History (2)')
    expect(history.getAttribute('href')).toBe(
      '/api/view-comms?company=StaffCo&title=Staff%20Engineer%20(client)&key=staffco%3A%3Astaff%20engineer',
    )
    expect(history.title).toBe('Export and open full communications ODT (2 messages)')
    expect(button(rowFor(host, 'talentry::staff engineer'), 'History (1)').title).toBe(
      'Export and open full communications ODT (1 message)',
    )
    const silent = rowFor(host, 'recruitco::platform engineer')
    expect(silent.cells[5].textContent).toContain('No messages')
    expect(silent.querySelector('a[href^="/api/view-comms"]')).toBeNull()
  })

  it('asks the local API to export the history when a History link is clicked', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
    await click(button(host, 'History (1)'))
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/view-comms?company=Talentry&title=Staff%20Software%20Engineer&key=talentry%3A%3Astaff%20engineer',
      { cache: 'no-store' },
    )
  })

  it('opens Manage lead on a copy with its current status', async () => {
    const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
    const row = rowFor(host, 'talentry::staff engineer')
    await click(button(row, 'Manage lead ▾'))
    expect(row.querySelector('.manage-lead-current')?.textContent).toBe('Current status: Closed - skipped')
  })

  it('links a copy’s company and title to their folders on the file share', async () => {
    const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
    const staffco = rowFor(host, 'staffco::staff engineer')
    expect(staffco.querySelector('a.company-link')?.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/StaffCo')
    expect(staffco.querySelector('a.title-link')?.getAttribute('href')).toBe(
      'smb://mini1.local/Resumes/2026/StaffCo/Staff%20Engineer%20(client)',
    )
    const talentry = rowFor(host, 'talentry::staff engineer')
    expect(talentry.querySelector('a.company-link')).toBeNull()
    expect(talentry.querySelector('a.title-link')).toBeNull()
  })

  it('uses the local folder helper on the server Mac, and a dead link for a folder outside the share', async () => {
    setPageUrl(SERVER_URL)
    const { host } = await mount(
      <DuplicatesSkippedPanel
        leads={[STAFFCO, copyOfHooli({ normalizedKey: 'odd::copy', companyFolderPath: '/tmp/elsewhere', folderPath: '/tmp/elsewhere/role' })]}
      />,
    )
    expect(rowFor(host, 'staffco::staff engineer').querySelector('a.company-link')?.getAttribute('href')).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/StaffCo')}`,
    )
    const odd = rowFor(host, 'odd::copy')
    expect(odd.querySelector('a.company-link')?.getAttribute('href')).toBe('#')
    expect(odd.querySelector('a.title-link')?.getAttribute('href')).toBe('#')
  })

  describe('which folders start open', () => {
    it('opens only the first folder when there are three or fewer', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      expect(groups(host).map((g) => g.open)).toEqual([true, false])
      expect(host.querySelector('.dup-group-focused')).toBeNull()
    })

    it('opens none when there are more than three', async () => {
      const many = ['a', 'b', 'c', 'd'].map((n) =>
        archivedLead({
          normalizedKey: `copy::${n}`,
          duplicateOfKey: `survivor::${n}`,
          duplicateOfCompany: `Company ${n}`,
          duplicateOfTitle: 'Role',
        }),
      )
      const { host } = await mount(<DuplicatesSkippedPanel leads={many} />)
      expect(groups(host).map((g) => g.open)).toEqual([false, false, false, false])
    })

    it('opens and marks the folder that was jumped to, and still lists the others', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} focusSurvivorKey={HOOLI_KEY} />)
      expect(groupTitles(host)).toEqual(['Platform Engineer @ Initech', 'Staff Engineer @ Hooli'])
      expect(groups(host).map((g) => g.open)).toEqual([false, true])
      expect(groups(host).map((g) => g.className)).toEqual(['dup-group', 'dup-group dup-group-focused'])
    })
  })

  describe('jumped-to banner', () => {
    it('names the lead whose copies were jumped to and clears on request', async () => {
      const onClearFocus = vi.fn()
      const { host } = await mount(
        <DuplicatesSkippedPanel leads={ALL} focusSurvivorKey={HOOLI_KEY} onClearFocus={onClearFocus} />,
      )
      const banner = host.querySelector('.duplicate-filter-banner')!
      expect(squash(banner)).toMatch(/^Jumped to duplicates of Staff Engineer @ Hooli — its folder is expanded/)
      expect(banner.querySelector('strong')?.textContent).toBe('Staff Engineer @ Hooli')
      await click(button(banner, 'Clear'))
      expect(onClearFocus).toHaveBeenCalledTimes(1)
    })

    it('shows the lead key when that lead has no copies here, and no Clear without a handler', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} focusSurvivorKey="acme::data engineer" />)
      const banner = host.querySelector('.duplicate-filter-banner')!
      expect(banner.querySelector('strong')?.textContent).toBe('acme::data engineer')
      expect(findButton(banner, 'Clear')).toBeUndefined()
      // Nothing to focus, so nothing is opened for it either.
      expect(groups(host).map((g) => g.open)).toEqual([false, false])
    })

    it('is absent when nothing was jumped to', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      expect(host.querySelector('.duplicate-filter-banner')).toBeNull()
    })

    it('marks the copy that was jumped to', async () => {
      const { host } = await mount(
        <DuplicatesSkippedPanel leads={ALL} focusSurvivorKey={HOOLI_KEY} highlightKey="talentry::staff engineer" />,
      )
      expect(rowFor(host, 'talentry::staff engineer').className).toBe('lead-highlight')
      expect(host.querySelectorAll('tr.lead-highlight')).toHaveLength(1)
    })
  })

  describe('going to the surviving lead', () => {
    it('jumps from the folder heading, keeping the click from the browser and the rest of the page', async () => {
      const onJumpToSurvivor = vi.fn()
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} onJumpToSurvivor={onJumpToSurvivor} />)
      const link = button(groups(host)[1].querySelector('summary')!, 'Go to this lead →')
      expect(link.getAttribute('href')).toBe('#lead-hooli--staff-engineer')
      expect(link.title).toBe('Jump to this lead wherever it currently lives')
      const pageClick = vi.fn()
      document.body.addEventListener('click', pageClick)

      // Prevented: the browser neither follows the #anchor nor toggles the folder.
      // (happy-dom toggles <details> before React sees the click, so `open` is not checked here.)
      expect(await clickPrevented(link)).toBe(true)
      expect(onJumpToSurvivor).toHaveBeenCalledTimes(1)
      expect(onJumpToSurvivor).toHaveBeenCalledWith(HOOLI_KEY)
      expect(pageClick).not.toHaveBeenCalled()
      document.body.removeEventListener('click', pageClick)
    })

    it('jumps from a copy’s "Duplicate of" link', async () => {
      const onJumpToSurvivor = vi.fn()
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} onJumpToSurvivor={onJumpToSurvivor} />)
      const link = rowFor(host, 'recruitco::platform engineer').querySelector<HTMLAnchorElement>('a.duplicate-of-link')!
      expect(link.textContent).toBe('Initech — Platform Engineer')
      expect(link.getAttribute('href')).toBe('#lead-initech--platform-engineer')
      expect(link.title).toBe('Go to Platform Engineer @ Initech')

      expect(await clickPrevented(link)).toBe(true)
      expect(onJumpToSurvivor).toHaveBeenCalledWith(INITECH_KEY)
    })

    it('shows the surviving lead as plain text when the page gives it nowhere to jump', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      expect(findButton(host, 'Go to this lead →')).toBeUndefined()
      expect(host.querySelector('a.duplicate-of-link')).toBeNull()
      const cell = rowFor(host, 'recruitco::platform engineer').cells[4]
      expect(cell.querySelector('span.muted')?.textContent).toBe('Initech — Platform Engineer')
    })
  })

  describe('search box', () => {
    it.each([
      ['the surviving lead’s company', 'hooli', ['Staff Engineer @ Hooli']],
      ['the surviving lead’s title', 'platform eng', ['Platform Engineer @ Initech']],
      ['a copy’s company', 'TALENTRY', ['Staff Engineer @ Hooli']],
      ['a copy’s title', '(contract)', ['Platform Engineer @ Initech']],
      ['a copy’s recruiter name', 'robin', ['Staff Engineer @ Hooli']],
      ['a copy’s recruiter email', 'staffco.example', ['Staff Engineer @ Hooli']],
      ['a copy’s recruiter phone', '555-0142', ['Staff Engineer @ Hooli']],
      ['a word both folders share', 'engineer', ['Platform Engineer @ Initech', 'Staff Engineer @ Hooli']],
    ])('finds a folder by %s', async (_field, query, expected) => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      await type(searchBox(host), query)
      expect(groupTitles(host)).toEqual(expected)
    })

    it('keeps every copy in a folder that matched, and ignores spaces around the search', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      await type(searchBox(host), '  talentry ')
      expect(groups(host)).toHaveLength(1)
      expect(groups(host)[0].querySelectorAll('tbody tr')).toHaveLength(2)
    })

    it('says no duplicate sets match, quoting the search, and recovers when cleared', async () => {
      const { host } = await mount(<DuplicatesSkippedPanel leads={ALL} />)
      expect(host.querySelector('.empty-hint')).toBeNull()
      await type(searchBox(host), 'zebra')
      expect(groups(host)).toHaveLength(0)
      expect(host.querySelector('.empty-hint')?.textContent).toBe('No duplicate sets match "zebra".')
      await type(searchBox(host), '')
      expect(groups(host)).toHaveLength(2)
      expect(host.querySelector('.empty-hint')).toBeNull()
    })
  })

  describe('all-tabs search', () => {
    it('is offered only when the page wires up both the jump and the toggle', async () => {
      const { host, rerender } = await mount(<DuplicatesSkippedPanel leads={ALL} onAllTabsSearchChange={() => {}} />)
      expect(host.querySelector('.all-tabs-toggle')).toBeNull()
      await rerender(<DuplicatesSkippedPanel leads={ALL} onJumpToResult={() => {}} onAllTabsSearchChange={() => {}} />)
      expect(host.querySelector('.all-tabs-toggle')?.textContent).toBe('All tabs')
    })

    it('tells the page when the All tabs box is ticked', async () => {
      const onAllTabsSearchChange = vi.fn()
      const { host } = await mount(
        <DuplicatesSkippedPanel leads={ALL} onJumpToResult={() => {}} onAllTabsSearchChange={onAllTabsSearchChange} />,
      )
      await click(host.querySelector('.all-tabs-toggle input')!)
      expect(onAllTabsSearchChange).toHaveBeenCalledWith(true)
    })

    it('lists matches from other tabs for the typed search and jumps to the one clicked', async () => {
      const onJumpToResult = vi.fn()
      const { host } = await mount(
        <DuplicatesSkippedPanel
          leads={ALL}
          searchIndex={INDEX}
          onJumpToResult={onJumpToResult}
          allTabsSearch
          onAllTabsSearchChange={() => {}}
        />,
      )
      await type(searchBox(host), 'acme')
      expect(groups(host)).toHaveLength(0)
      const hit = host.querySelector('button.global-search-result')!
      expect(hit.querySelector('.global-search-result-main')?.textContent).toBe('Data Engineer @ Acme')
      await click(hit)
      expect(onJumpToResult).toHaveBeenCalledWith(INDEX[0])
    })

    it('has nothing to search across tabs when the page passes no index', async () => {
      const { host } = await mount(
        <DuplicatesSkippedPanel leads={ALL} onJumpToResult={() => {}} allTabsSearch onAllTabsSearchChange={() => {}} />,
      )
      await type(searchBox(host), 'hooli')
      expect(host.querySelector('.global-search-empty')?.textContent).toBe('No matches anywhere for "hooli".')
    })
  })
})
