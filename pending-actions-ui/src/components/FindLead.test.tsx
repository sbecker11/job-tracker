import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FindLead, statusLabel, type FindLeadResult, type FoundLead } from './FindLead'
import { OFFICE_URL, button, cleanup, flush, jsonResponse, mount, setPageUrl, type } from '../testing/dom'

function lead(over: Partial<FoundLead> = {}): FoundLead {
  return {
    normalized_key: 'adobe::forwarddeployed ai engineer',
    company: 'Adobe',
    title: 'Forward Deployed Engineer',
    status: 'following_up',
    recruiter: 'Palash Kumar Agarwal',
    summary: ['2026-07-18 Found', '2026-11-10 Applied', 'Your last message: 2026-12-28 (linkedin)'],
    ...over,
  }
}

function result(over: Partial<FindLeadResult> = {}): FindLeadResult {
  return { query: 'adobe', leads: [], total: 0, error: '', ...over }
}

const onOpenLead = vi.fn()

async function find(host: HTMLElement, query: string) {
  await type(host.querySelector<HTMLInputElement>('#find-lead-q')!, query)
  await act(async () => {
    host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
  await flush()
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('statusLabel', () => {
  it('reads like words', () => {
    expect(statusLabel('following_up')).toBe('following up')
    expect(statusLabel('')).toBe('unknown')
  })
})

describe('FindLead', () => {
  it('asks for at least two characters and sends nothing', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    await find(host, ' a ')
    expect(host.querySelector('.find-mail-error')?.textContent).toBe('Type at least 2 characters.')
    expect(host.querySelector('.find-mail-results')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('lists each matching lead with its history and opens the one chosen', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(
        result({
          leads: [lead(), lead({ normalized_key: 'adobe::data architect', title: 'Data Architect', status: 'skipped', recruiter: '', summary: [] })],
          total: 2,
        }),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    await find(host, '  adobe  ')

    expect(fetchMock).toHaveBeenCalledWith('/api/find-lead?q=adobe', { cache: 'no-store' })
    expect(host.querySelector('h3')!.textContent).toBe('2 leads matched')
    const items = [...host.querySelectorAll<HTMLElement>('.find-mail-group > ul > li')]
    expect(items).toHaveLength(2)
    expect(items[0].querySelector('.find-mail-lead-label')!.textContent).toBe('Adobe — Forward Deployed Engineer')
    expect(items[0].querySelector('.find-mail-folder')!.textContent).toBe('Palash Kumar Agarwal')
    expect([...items[0].querySelectorAll('.find-lead-summary li')].map((li) => li.textContent)).toEqual([
      '2026-07-18 Found',
      '2026-11-10 Applied',
      'Your last message: 2026-12-28 (linkedin)',
    ])
    expect(items[1].querySelector('.find-lead-summary')).toBeNull()
    expect(items[1].querySelector('.find-mail-folder')).toBeNull()

    await act(async () => {
      button(items[1], 'Open lead (skipped)').click()
    })
    expect(onOpenLead).toHaveBeenCalledWith('adobe::data architect')
    await act(async () => {
      button(items[0], 'Open lead (following up)').click()
    })
    expect(onOpenLead).toHaveBeenLastCalledWith('adobe::forwarddeployed ai engineer')
  })

  it('says one lead, says none, and says when the list is cut short', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(result({ leads: [lead()], total: 1 })))
      .mockResolvedValueOnce(jsonResponse(result({ leads: [] })))
      .mockResolvedValueOnce(jsonResponse(result({ leads: [lead()], total: 40 })))
      .mockResolvedValueOnce(jsonResponse({ query: 'x', leads: [lead()], error: '' }))
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    await find(host, 'adobe')
    expect(host.querySelector('h3')!.textContent).toBe('1 lead matched')
    await find(host, 'zzz')
    expect(host.querySelector('h3')!.textContent).toBe('No lead matched — try fewer words or another spelling.')
    expect(host.querySelector('.find-mail-group ul')).toBeNull()
    await find(host, 'engineer')
    expect(host.querySelector('h3')!.textContent).toBe('40 leads matched — showing the 1 most recently active')
    await find(host, 'xx')
    expect(host.querySelector('h3')!.textContent).toBe('1 lead matched')
  })

  it("shows the server's own message and hides results", async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result({ error: 'Type at least 2 characters.' }))))
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    await find(host, 'ab')
    expect(host.querySelector('.find-mail-error')!.textContent).toBe('Type at least 2 characters.')
    expect(host.querySelector('.find-mail-results')).toBeNull()
  })

  it('explains a failed request and how to start the API', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, false, 502)))
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    await find(host, 'adobe')
    expect(host.querySelector('.find-mail-error')!.textContent).toBe('Find lead failed (502).')

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('Failed to fetch')))
    await find(host, 'adobe ')
    expect(host.querySelector('.find-mail-error')!.textContent).toContain('Failed to fetch. Start: python scripts/find_mail_api.py')
    expect(host.querySelector('.find-mail-results')).toBeNull()

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue('offline'))
    await find(host, 'adobe')
    expect(host.querySelector('.find-mail-error')!.textContent).toContain('offline. Start:')

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => Promise.reject('bad json') } as unknown as Response),
    )
    await find(host, 'adobe  ')
    expect(host.querySelector('.find-mail-error')!.textContent).toBe('bad json')
  })
})

describe('FindLead: the / key', () => {
  function press(target: EventTarget, init: KeyboardEventInit = {}): KeyboardEvent {
    const event = new KeyboardEvent('keydown', { key: '/', bubbles: true, cancelable: true, ...init })
    target.dispatchEvent(event)
    return event
  }

  it('puts the cursor in Find lead from anywhere on the page', async () => {
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    const box = host.querySelector<HTMLInputElement>('#find-lead-q')!
    const event = press(document.body)
    expect(event.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(box)
  })

  it('leaves / alone while typing, with a modifier, or for another key', async () => {
    const { host } = await mount(<FindLead onOpenLead={onOpenLead} />)
    const other = document.createElement('textarea')
    document.body.appendChild(other)
    other.focus()
    expect(press(other).defaultPrevented).toBe(false)
    expect(document.activeElement).toBe(other)
    expect(press(document.body, { metaKey: true }).defaultPrevented).toBe(false)
    expect(press(document.body, { key: 'a' }).defaultPrevented).toBe(false)
    other.remove()
    expect(host.querySelector('#find-lead-q')).toBeTruthy()
  })

  it('does nothing once Find lead is gone', async () => {
    await mount(<FindLead onOpenLead={onOpenLead} />)
    cleanup()
    expect(press(document.body).defaultPrevented).toBe(false)
  })
})
