import { afterEach, describe, expect, it, vi } from 'vitest'
import { ContactFilterBar, LEAD_SORT_OPTIONS, statusFilterOptions } from './ContactFilterBar'
import { choose, cleanup, mount } from '../testing/dom'

const onSelectStage = vi.fn()
const onSelectStatus = vi.fn()
const onSelectSort = vi.fn()

function bar(over: Partial<Parameters<typeof ContactFilterBar>[0]> = {}) {
  return (
    <ContactFilterBar
      stageOptions={[
        { id: 'all', label: 'All work', count: 12 },
        { id: 'tier-1', label: 'Answer today', count: 3 },
        { id: 'archived', label: 'Closed', count: 40 },
      ]}
      activeStage="all"
      onSelectStage={onSelectStage}
      statusOptions={[
        { value: 'active', label: 'Active work', count: 12 },
        { value: 'any', label: 'Any status', count: 52 },
        { value: 'applied', label: 'Applied', count: 4 },
      ]}
      activeStatus="active"
      onSelectStatus={onSelectStatus}
      activeSort="priority"
      onSelectSort={onSelectSort}
      {...over}
    />
  )
}

function selects(host: HTMLElement) {
  const byLabel = (label: string) => host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
  return {
    section: byLabel('Filter leads by section'),
    status: byLabel('Filter leads by status'),
    sort: byLabel('Sort leads'),
  }
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.useRealTimers()
})

describe('ContactFilterBar', () => {
  it('lists every section and status with its count, and the three sort orders', async () => {
    const { host } = await mount(bar())
    const { section, status, sort } = selects(host)
    expect([...section.options].map((o) => o.textContent)).toEqual(['All work (12)', 'Answer today (3)', 'Closed (40)'])
    expect([...status.options].map((o) => o.textContent)).toEqual(['Active work (12)', 'Any status (52)', 'Applied (4)'])
    expect([...sort.options].map((o) => o.textContent)).toEqual(LEAD_SORT_OPTIONS.map((o) => o.label))
    expect(section.value).toBe('all')
    expect(status.value).toBe('active')
    expect(sort.value).toBe('priority')
  })

  it('reports each choice to its own handler', async () => {
    const { host } = await mount(bar())
    const { section, status, sort } = selects(host)
    await choose(section, 'tier-1')
    await choose(status, 'applied')
    await choose(sort, 'age_desc')
    expect(onSelectStage).toHaveBeenCalledWith('tier-1')
    expect(onSelectStatus).toHaveBeenCalledWith('applied')
    expect(onSelectSort).toHaveBeenCalledWith('age_desc')
  })

  it('puts the chosen value back after the browser restores an old one on reload', async () => {
    vi.useFakeTimers()
    const { host } = await mount(bar({ activeStage: 'tier-1' }))
    const { section, sort } = selects(host)

    // Chrome writes the previous session's choice into the element without an event.
    section.value = 'archived'
    vi.advanceTimersByTime(0)
    expect(section.value).toBe('tier-1')

    sort.value = 'age_asc'
    window.dispatchEvent(new Event('pageshow'))
    expect(sort.value).toBe('priority')
  })
})

describe('statusFilterOptions', () => {
  it('starts with Active work and Any status, then the statuses in use, then unknown ones by name', () => {
    expect(statusFilterOptions({ skipped: 30, new: 5, zebra: 1, alpha: 2, applied: 0 }, 12, 52)).toEqual([
      { value: 'active', label: 'Active work', count: 12 },
      { value: 'any', label: 'Any status', count: 52 },
      { value: 'new', label: 'New', count: 5 },
      { value: 'skipped', label: 'Closed - skipped', count: 30 },
      { value: 'alpha', label: 'alpha', count: 2 },
      { value: 'zebra', label: 'zebra', count: 1 },
    ])
  })
})
