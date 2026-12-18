import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HistoryLink } from './HistoryLink'
import { cleanup, click, flush, jsonResponse, mount } from '../testing/dom'

const HREF = '/api/view-comms?company=Acme%20%26%20Sons&title=Data%20Engineer'
const API_HREF = `http://127.0.0.1:3175${HREF}`
const HELP =
  ' History is opened by the local API on 127.0.0.1:3175 — restart it with: ' +
  'launchctl kickstart -k gui/$(id -u)/com.sbecker11.job-tracker.find-mail-api'

/** Fake fetch answering each call from `answers`, in order; a function answer is called. */
function stubFetch(...answers: (Response | (() => Promise<Response>))[]) {
  const fake = vi.fn(async (_url: string, _init?: RequestInit): Promise<Response> => {
    const next = answers.shift()
    if (!next) throw new Error('unexpected fetch')
    return typeof next === 'function' ? next() : next
  })
  vi.stubGlobal('fetch', fake)
  return fake
}

function link(host: HTMLElement): HTMLAnchorElement {
  return host.querySelector<HTMLAnchorElement>('a')!
}

function errorText(host: HTMLElement): string | undefined {
  return host.querySelector('.find-mail-error')?.textContent ?? undefined
}

/** hrefs of links whose click the component let through, so the browser would follow them. */
let followed: string[] = []
function catchNavigation(event: Event) {
  const a = event.target instanceof Element ? event.target.closest('a') : null
  if (a && !event.defaultPrevented) followed.push(a.getAttribute('href') || '')
  // happy-dom would otherwise open the link's address.
  event.preventDefault()
}

beforeEach(() => {
  followed = []
  document.addEventListener('click', catchNavigation)
})

afterEach(() => {
  document.removeEventListener('click', catchNavigation)
  cleanup()
  vi.unstubAllGlobals()
})

describe('HistoryLink', () => {
  it('shows nothing for a lead without both a company and a title', async () => {
    const { host, rerender } = await mount(<HistoryLink company="Acme" />)
    expect(host.innerHTML).toBe('')
    await rerender(<HistoryLink title="Data Engineer" />)
    expect(host.innerHTML).toBe('')
    await rerender(<HistoryLink company="  " title="Data Engineer" />)
    expect(host.innerHTML).toBe('')
  })

  it('is a History button that links to the communications export for the lead', async () => {
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    const a = link(host)
    expect(a.textContent).toBe('History')
    expect(a.className).toBe('btn')
    expect(a.getAttribute('href')).toBe(HREF)
    expect(a.title).toBe('Export and open full communications ODT for this lead')
    expect(a.getAttribute('aria-busy')).toBe('false')
    expect(errorText(host)).toBeUndefined()
  })

  it('links with the lead key so a lead stored under a placeholder key is found', async () => {
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" normalizedKey="tbd::role tbd" />)
    expect(link(host).getAttribute('href')).toBe(`${HREF}&key=tbd%3A%3Arole%20tbd`)
  })

  it('takes its label, style and tooltip from the caller', async () => {
    const { host } = await mount(
      <HistoryLink
        company="Acme & Sons"
        title="Data Engineer"
        label="View communications"
        className="btn link"
        titleAttr="Open the message history"
      />,
    )
    const a = link(host)
    expect(a.textContent).toBe('View communications')
    expect(a.className).toBe('btn link')
    expect(a.title).toBe('Open the message history')
  })

  it('asks the page server to open the history and does not leave the page', async () => {
    const fetched = stubFetch(jsonResponse({ ok: true }))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(fetched).toHaveBeenCalledTimes(1)
    expect(fetched).toHaveBeenCalledWith(HREF, { cache: 'no-store' })
    expect(followed).toEqual([])
    expect(link(host).textContent).toBe('History')
    expect(errorText(host)).toBeUndefined()
  })

  it('says "Opening…" while the request is out', async () => {
    let finish: (res: Response) => void = () => {}
    stubFetch(() => new Promise<Response>((resolve) => (finish = resolve)))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(link(host).textContent).toBe('Opening…')
    expect(link(host).getAttribute('aria-busy')).toBe('true')
    await act(async () => finish(jsonResponse({ ok: true })))
    await flush()
    expect(link(host).textContent).toBe('History')
    expect(link(host).getAttribute('aria-busy')).toBe('false')
  })

  it('tries the local API directly when the page server cannot do it', async () => {
    const fetched = stubFetch(jsonResponse({}, false, 404), jsonResponse({ ok: true }))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(fetched.mock.calls.map((c) => c[0])).toEqual([HREF, API_HREF])
    expect(errorText(host)).toBeUndefined()
  })

  it('counts an answer that is not JSON as opened', async () => {
    const fetched = stubFetch({ ...jsonResponse({}), json: async () => Promise.reject(new Error('not json')) })
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(fetched).toHaveBeenCalledTimes(1)
    expect(errorText(host)).toBeUndefined()
  })

  it("shows the API's own error when both tries are refused", async () => {
    stubFetch(jsonResponse({}, false, 502), jsonResponse({ ok: false, error: 'No conversations stored for this lead' }))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toBe(`No conversations stored for this lead.${HELP}`)
    expect(link(host).textContent).toBe('History')
  })

  it('shows the status and address when a refusal comes with no message', async () => {
    stubFetch(jsonResponse({}, false, 502), jsonResponse({}, false, 500))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toBe(`500 from ${API_HREF}.${HELP}`)
  })

  it('shows why when the API cannot be reached at all', async () => {
    stubFetch(
      () => Promise.reject(new Error('Failed to fetch')),
      () => Promise.reject(new Error('Connection refused')),
    )
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toBe(`Failed to fetch.${HELP}`)
  })

  it('says the API is not running when the page proxy answers 502 and the direct try cannot connect', async () => {
    stubFetch(jsonResponse({}, false, 502), () => Promise.reject(new TypeError('Failed to fetch')))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toBe(`The find-mail API (port 3175) is not running.${HELP}`)
  })

  it('shows a failure that is not an Error object as text', async () => {
    stubFetch(
      () => Promise.reject('offline'),
      () => Promise.reject('still offline'),
    )
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toBe(`offline.${HELP}`)
  })

  it('clears the earlier error when the next click works', async () => {
    stubFetch(jsonResponse({}, false, 502), jsonResponse({}, false, 500), jsonResponse({ ok: true }))
    const { host } = await mount(<HistoryLink company="Acme & Sons" title="Data Engineer" />)
    await click(link(host))
    expect(errorText(host)).toContain('500 from')
    await click(link(host))
    expect(errorText(host)).toBeUndefined()
  })
})
