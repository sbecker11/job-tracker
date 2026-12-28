import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FindMailSearch, type FindMailHit, type FindMailResult } from './FindMailSearch'
import { OFFICE_URL, button, cleanup, flush, jsonResponse, mount, setPageUrl, type } from '../testing/dom'

function hit(over: Partial<FindMailHit> = {}): FindMailHit {
  return {
    source: 'db',
    when: '',
    from_address: 'pat@acme.example',
    subject: 'Data Engineer role',
    date: '2026-11-03',
    folder: '',
    snippet: 'Six month contract, remote.',
    company: 'Acme',
    title: 'Data Engineer',
    job_key: 'acme::data engineer',
    contact_name: 'Pat Example',
    lead_href: '#lead-acme--data-engineer',
    ...over,
  }
}

function result(over: Partial<FindMailResult> = {}): FindMailResult {
  return { query: 'acme', imap: [], db: [], imap_error: '', ...over }
}

const onOpenLead = vi.fn()

async function search(host: HTMLElement, query: string) {
  await type(host.querySelector<HTMLInputElement>('#find-mail-q')!, query)
  await act(async () => {
    host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
  await flush()
}

function groups(host: HTMLElement) {
  const [imap, db] = [...host.querySelectorAll<HTMLElement>('.find-mail-group')]
  return { imap, db }
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('FindMailSearch', () => {
  it('asks for at least two characters and sends nothing', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindMailSearch />)
    await search(host, ' a ')
    expect(host.querySelector('.find-mail-error')?.textContent).toBe('Type at least 2 characters.')
    expect(host.querySelector('.find-mail-results')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('searches the local API with the trimmed query and shows both result groups', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(
        result({
          imap: [
            hit({
              source: 'imap',
              company: '',
              title: '',
              job_key: '',
              lead_href: '',
              folder: 'INBOX',
              subject: '',
              contact_name: '',
              body: 'Hi Shawn,\n\nSix month contract, remote.\n\nPat',
            }),
          ],
          db: [
            hit({
              status: 'applied',
              folder_path: '/Users/someone/Desktop/Resumes/2026/Acme/Data_Engineer',
              company_folder_path: '/Users/someone/Desktop/Resumes/2026/Acme',
            }),
          ],
        }),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindMailSearch onOpenLead={onOpenLead} />)
    await search(host, '  acme data  ')

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith('/api/find-mail?q=acme%20data', { cache: 'no-store' })
    expect(host.querySelector('.find-mail-error')).toBeNull()

    const { imap, db } = groups(host)
    expect(imap.querySelector('h3')!.textContent).toBe('On Spexture now (all IMAP folders)')
    expect(imap.querySelector('.find-mail-hit-head strong')!.textContent).toBe('(no subject)')
    expect(imap.querySelector('.find-mail-folder')!.textContent).toBe('INBOX')
    expect(imap.querySelector('.find-mail-meta')!.textContent).toBe('pat@acme.example · Six month contract, remote. · 2026-11-03')
    expect(imap.querySelector('.find-mail-path')).toBeNull()
    expect(imap.textContent).not.toContain('Open in Hostinger')
    expect(imap.querySelector('.find-mail-body')).toBeNull()
    const show = button(imap, 'Show message')
    expect(show.getAttribute('aria-expanded')).toBe('false')
    await act(async () => {
      show.click()
    })
    expect(imap.querySelector('.find-mail-body')!.textContent).toBe('Hi Shawn,\n\nSix month contract, remote.\n\nPat')
    const hide = button(imap, 'Hide message')
    expect(hide.getAttribute('aria-expanded')).toBe('true')
    await act(async () => {
      hide.click()
    })
    expect(imap.querySelector('.find-mail-body')).toBeNull()
    expect(imap.textContent).not.toContain('Open lead')

    expect(db.querySelector('.company-link')!.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Acme')
    expect(db.querySelector('.title-link')!.getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Acme/Data_Engineer')
    expect(db.querySelector('.find-mail-lead-label')!.textContent).toBe('Acme — Data Engineer')
    expect(db.querySelector('.find-mail-path')!.textContent).toBe('~/Desktop/Resumes/2026/Acme/Data_Engineer')
    expect(db.querySelector('.find-mail-meta')!.textContent).toContain('Pat Example')
    expect(button(db, 'Open folder').getAttribute('href')).toBe('smb://mini1.local/Resumes/2026/Acme/Data_Engineer')
    expect(button(db, 'History').getAttribute('href')).toBe('/api/view-comms?company=Acme&title=Data%20Engineer&key=acme%3A%3Adata%20engineer')
    expect(db.textContent).not.toContain('Show message')
  })

  it('jumps to the lead in the list instead of following the link', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result({ db: [hit({ status: 'applied' })] }))))
    const { host } = await mount(<FindMailSearch onOpenLead={onOpenLead} />)
    await search(host, 'acme')
    const open = button(host, 'Open lead (applied)')
    expect(open.getAttribute('href')).toBe('#lead-acme--data-engineer')
    const event = new MouseEvent('click', { bubbles: true, cancelable: true })
    await act(async () => {
      open.dispatchEvent(event)
    })
    expect(event.defaultPrevented).toBe(true)
    expect(onOpenLead).toHaveBeenCalledWith('acme::data engineer')
  })

  it('leaves the lead link alone when nothing handles the jump', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result({ db: [hit({})] }))))
    const { host } = await mount(<FindMailSearch />)
    await search(host, 'acme')
    const event = new MouseEvent('click', { bubbles: true, cancelable: true })
    await act(async () => {
      button(host, 'Open lead').dispatchEvent(event)
    })
    expect(event.defaultPrevented).toBe(false)
  })

  it('shows plain text where there is no folder, and the server\'s own folder label when given', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse(
          result({
            db: [
              hit({ company: 'Acme', title: '', folder_display: ' Acme (company folder) ', job_key: '', lead_href: '' }),
              hit({ company: '', title: 'Platform Engineer', folder_path: 'relative/elsewhere', job_key: 'k2' }),
              hit({ company: 'Globex', title: 'SRE', company_folder_path: '/somewhere/else/Globex', job_key: 'k3' }),
            ],
          }),
        ),
      ),
    )
    const { host } = await mount(<FindMailSearch />)
    await search(host, 'engineer')
    const items = [...groups(host).db.querySelectorAll('li')]
    expect(items).toHaveLength(3)
    expect(items[0].querySelector('.find-mail-lead-label')!.textContent).toBe('Acme')
    expect(items[0].querySelector('a.company-link')).toBeNull()
    expect(items[0].querySelector('.find-mail-path')!.textContent).toBe('Acme (company folder)')
    expect(items[0].textContent).not.toContain('History')
    expect(items[1].querySelector('.find-mail-lead-label')!.textContent).toBe('Platform Engineer')
    expect(items[1].querySelector('.find-mail-path a')!.textContent).toBe('relative/elsewhere')
    // A path outside the résumé folders cannot be opened, so it is shown as text.
    expect(items[2].querySelector('.find-mail-path')!.textContent).toBe('/somewhere/else/Globex')
    expect(items[2].querySelector('.find-mail-path a')).toBeNull()
    expect(items[2].textContent).not.toContain('Open folder')
  })

  it('shows the empty wording per group and an IMAP error next to the tracker results', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse(result({ imap_error: 'IMAP login failed.', db: [hit({})] }))),
    )
    const { host } = await mount(<FindMailSearch />)
    await search(host, 'acme')
    expect(host.querySelector('.find-mail-error')!.textContent).toBe('IMAP login failed.')
    const { imap, db } = groups(host)
    expect(imap.querySelector('.find-mail-empty')!.textContent).toMatch(/^No IMAP match/)
    expect(db.querySelectorAll('li')).toHaveLength(1)

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result())))
    await search(host, 'nothing')
    expect(host.querySelector('.find-mail-error')).toBeNull()
    expect(groups(host).db.querySelector('.find-mail-empty')!.textContent).toMatch(/^No stored lead/)
  })

  it('shows Searching… while waiting and disables the button', async () => {
    let finish: (r: Response) => void = () => {}
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => (finish = resolve))))
    const { host } = await mount(<FindMailSearch />)
    await search(host, 'acme')
    const submit = host.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(submit.textContent).toBe('Searching…')
    expect(submit.disabled).toBe(true)
    await act(async () => finish(jsonResponse(result())))
    await flush()
    expect(submit.textContent).toBe('Search')
    expect(submit.disabled).toBe(false)
  })

  it('tries the API directly when the proxied path fails, then explains how to start it', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({}, false, 502))
      .mockResolvedValueOnce(jsonResponse(result({ db: [hit({})] })))
    vi.stubGlobal('fetch', fetchMock)
    const { host } = await mount(<FindMailSearch />)
    await search(host, 'acme')
    expect(fetchMock.mock.calls.map((c) => c[0])).toEqual(['/api/find-mail?q=acme', 'http://127.0.0.1:3175/api/find-mail?q=acme'])
    expect(groups(host).db.querySelectorAll('li')).toHaveLength(1)

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, false, 500)))
    await search(host, 'acme')
    expect(host.querySelector('.find-mail-results')).toBeNull()
    expect(host.querySelector('.find-mail-error')!.textContent).toBe(
      '500 from http://127.0.0.1:3175/api/find-mail?q=acme. Start: python scripts/find_mail_api.py  — or re-run tools/pending-actions-ui-server/install.sh',
    )

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    await search(host, 'acme')
    expect(host.querySelector('.find-mail-error')!.textContent).toMatch(/^Failed to fetch\. Start:/)

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue('offline'))
    await search(host, 'acme')
    expect(host.querySelector('.find-mail-error')!.textContent).toMatch(/^offline\. Start:/)
  })
})
