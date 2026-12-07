import { afterEach, describe, expect, it, vi } from 'vitest'
import { AllTabsToggle } from './AllTabsToggle'
import { cleanup, click, mount } from '../testing/dom'
import type { GlobalSearchResult } from '../priorityQueue'

const INDEX: GlobalSearchResult[] = [
  {
    normalizedKey: 'acme::data engineer',
    company: 'Acme',
    title: 'Data Engineer',
    recruiterName: 'Pat Example',
    recruiterEmail: 'pat@acme.example',
    recruiterPhone: '555-0101',
    status: 'new',
    tab: 'clarify',
  },
  { normalizedKey: 'globex::ml engineer', company: 'Globex', title: 'ML Engineer', tab: 'send_resume' },
  { normalizedKey: 'initech::platform engineer', company: 'Initech', title: 'Platform Engineer', status: 'applied', tab: 'wait_schedule' },
  { normalizedKey: 'hooli::staff engineer', company: 'Hooli', title: 'Staff Engineer', status: 'pursue', tab: 'decide_apply' },
  { normalizedKey: 'staffco::staff engineer', company: 'StaffCo', title: 'Staff Engineer', status: 'skipped', tab: 'duplicates_skipped' },
  { normalizedKey: 'umbrella::analyst', company: 'Umbrella', title: 'Analyst', status: 'following_up', tab: 'archived' },
  { normalizedKey: 'vandelay::importer', company: 'Vandelay', title: 'Importer', tab: 'all' },
]

interface Shown {
  main: string
  meta: string
}

function results(host: HTMLElement): Shown[] {
  return [...host.querySelectorAll('button.global-search-result')].map((b) => ({
    main: b.querySelector('.global-search-result-main')!.textContent!,
    meta: b.querySelector('.global-search-result-meta')!.textContent!,
  }))
}

function checkbox(host: HTMLElement): HTMLInputElement {
  return host.querySelector<HTMLInputElement>('label.all-tabs-toggle input[type="checkbox"]')!
}

async function toggle(over: Partial<Parameters<typeof AllTabsToggle>[0]> = {}) {
  return mount(
    <AllTabsToggle
      query=""
      searchIndex={INDEX}
      onJumpToResult={() => {}}
      allTabs={false}
      onAllTabsChange={() => {}}
      {...over}
    />,
  )
}

afterEach(() => {
  cleanup()
})

describe('AllTabsToggle', () => {
  it('is an unchecked "All tabs" box that shows no results while off, whatever is typed', async () => {
    const { host } = await toggle({ query: 'engineer' })
    expect(host.querySelector('label.all-tabs-toggle')?.textContent).toBe('All tabs')
    expect(checkbox(host).checked).toBe(false)
    expect(host.querySelector('.global-search-results')).toBeNull()
  })

  it('asks the page to turn all-tabs search on when ticked, and off when unticked', async () => {
    const onAllTabsChange = vi.fn()
    const { host, rerender } = await toggle({ onAllTabsChange })
    await click(checkbox(host))
    expect(onAllTabsChange).toHaveBeenLastCalledWith(true)

    await rerender(
      <AllTabsToggle query="" searchIndex={INDEX} onJumpToResult={() => {}} allTabs onAllTabsChange={onAllTabsChange} />,
    )
    expect(checkbox(host).checked).toBe(true)
    await click(checkbox(host))
    expect(onAllTabsChange).toHaveBeenLastCalledWith(false)
    expect(onAllTabsChange).toHaveBeenCalledTimes(2)
  })

  it('shows no results box while on but nothing has been typed', async () => {
    const { host } = await toggle({ allTabs: true, query: '   ' })
    expect(host.querySelector('.global-search-results')).toBeNull()
  })

  it('lists every lead that matches, with the tab it lives in and its status', async () => {
    const { host } = await toggle({ allTabs: true, query: ' engineer ' })
    expect(results(host)).toEqual([
      { main: 'Data Engineer @ Acme', meta: 'Clarify · new' },
      { main: 'ML Engineer @ Globex', meta: 'Send résumé' },
      { main: 'Platform Engineer @ Initech', meta: 'Wait / schedule · Applied' },
      { main: 'Staff Engineer @ Hooli', meta: 'Decide / apply · Pursue' },
      { main: 'Staff Engineer @ StaffCo', meta: '🔁 Duplicates skipped · Closed - skipped' },
    ])
  })

  it('names the archived and all-contact tabs too', async () => {
    const { host, rerender } = await toggle({ allTabs: true, query: 'umbrella' })
    expect(results(host)).toEqual([{ main: 'Analyst @ Umbrella', meta: 'Archived / decided · Following up' }])
    await rerender(
      <AllTabsToggle query="vandelay" searchIndex={INDEX} onJumpToResult={() => {}} allTabs onAllTabsChange={() => {}} />,
    )
    expect(results(host)).toEqual([{ main: 'Importer @ Vandelay', meta: 'All contact' }])
  })

  it('matches on the recruiter name, email and phone as well as company and title', async () => {
    const { host, rerender } = await toggle({ allTabs: true, query: 'pat example' })
    expect(results(host).map((r) => r.main)).toEqual(['Data Engineer @ Acme'])
    for (const query of ['pat@acme.example', '5550101']) {
      await rerender(
        <AllTabsToggle query={query} searchIndex={INDEX} onJumpToResult={() => {}} allTabs onAllTabsChange={() => {}} />,
      )
      expect(results(host).map((r) => r.main)).toEqual(['Data Engineer @ Acme'])
    }
  })

  it('says nothing matched anywhere, quoting the trimmed search', async () => {
    const { host } = await toggle({ allTabs: true, query: '  zebra  ' })
    expect(results(host)).toEqual([])
    expect(host.querySelector('.global-search-empty')?.textContent).toBe('No matches anywhere for "zebra".')
  })

  it('jumps to the lead that was clicked', async () => {
    const onJumpToResult = vi.fn()
    const { host } = await toggle({ allTabs: true, query: 'staff', onJumpToResult })
    const buttons = host.querySelectorAll('button.global-search-result')
    expect(buttons).toHaveLength(2)
    await click(buttons[1])
    expect(onJumpToResult).toHaveBeenCalledTimes(1)
    expect(onJumpToResult).toHaveBeenCalledWith(INDEX[4])
  })

  it('stops at twenty results', async () => {
    const many: GlobalSearchResult[] = Array.from({ length: 25 }, (_, i) => ({
      normalizedKey: `acme::role ${i}`,
      company: 'Acme',
      title: `Role ${i}`,
      tab: 'archived',
    }))
    const { host } = await toggle({ allTabs: true, query: 'acme', searchIndex: many })
    expect(results(host)).toHaveLength(20)
    expect(results(host)[19].main).toBe('Role 19 @ Acme')
  })

  it('updates the list when the search text changes', async () => {
    const { host, rerender } = await toggle({ allTabs: true, query: 'acme' })
    expect(results(host).map((r) => r.main)).toEqual(['Data Engineer @ Acme'])
    await rerender(
      <AllTabsToggle query="globex" searchIndex={INDEX} onJumpToResult={() => {}} allTabs onAllTabsChange={() => {}} />,
    )
    expect(results(host).map((r) => r.main)).toEqual(['ML Engineer @ Globex'])
    await rerender(
      <AllTabsToggle query="globex" searchIndex={INDEX} onJumpToResult={() => {}} allTabs={false} onAllTabsChange={() => {}} />,
    )
    expect(host.querySelector('.global-search-results')).toBeNull()
  })
})
