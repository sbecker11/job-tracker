import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { UnmatchedDecline } from './UnmatchedDecline'
import { choose, cleanup, click, findButton, mount, type } from '../testing/dom'
import type { DeclineReason } from '../types'

const REASONS: DeclineReason[] = [
  { code: 'location', label: 'Not remote', sentence: 'I am only looking at remote roles.' },
  { code: 'stack', label: 'Wrong stack', sentence: 'The stack is not a match for me.' },
  { code: 'other', label: 'Other', sentence: '' },
]

const MESSAGE_ID = 'imap:INBOX:4242'

/** The Decline link's helper URL, split into its parts. */
function declineLink(host: HTMLElement): { scheme: string; host: string; query: Record<string, string> } {
  const link = host.querySelector<HTMLAnchorElement>('a.btn')
  if (!link) throw new Error('Decline is not a link')
  const url = new URL(link.getAttribute('href')!)
  return { scheme: url.protocol, host: url.host, query: Object.fromEntries(url.searchParams) }
}

function reasonSelect(host: HTMLElement): HTMLSelectElement {
  return host.querySelector<HTMLSelectElement>('select[aria-label="Decline reason"]')!
}

function noteInput(host: HTMLElement): HTMLInputElement | null {
  return host.querySelector<HTMLInputElement>('input[aria-label="Custom decline reason"]')
}

/** hrefs of links whose click the component let through, so the browser would follow them. */
let followed: string[] = []
function catchNavigation(event: Event) {
  const link = event.target instanceof Element ? event.target.closest('a') : null
  if (link && !event.defaultPrevented) followed.push(link.getAttribute('href') || '')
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
})

describe('UnmatchedDecline', () => {
  it('offers every reason, with the first one chosen', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    const select = reasonSelect(host)
    expect([...select.options].map((o) => o.textContent)).toEqual(['Not remote', 'Wrong stack', 'Other'])
    expect(select.value).toBe('location')
    expect(noteInput(host)).toBeNull()
  })

  it('builds a decline-without-letter link for the pitch, with what is known about it', async () => {
    const { host } = await mount(
      <UnmatchedDecline
        messageId={MESSAGE_ID}
        channel="email"
        recruiterName="Pat Example"
        company="Acme & Sons"
        title="Data Engineer"
        reasons={REASONS}
      />,
    )
    expect(declineLink(host)).toEqual({
      scheme: 'declinelead:',
      host: 'decline',
      query: {
        message_id: MESSAGE_ID,
        reason: 'location',
        channel: 'email',
        letter: '0',
        company: 'Acme & Sons',
        title: 'Data Engineer',
        contact_name: 'Pat Example',
      },
    })
    // Spaces are %20 (the Swift helper reads "+" literally), and no lead key is sent.
    const href = host.querySelector('a.btn')!.getAttribute('href')!
    expect(href).toContain('contact_name=Pat%20Example')
    expect(href).not.toContain('key=')
  })

  it('treats a pitch with no channel as LinkedIn and leaves unknown fields out', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    expect(declineLink(host).query).toEqual({
      message_id: MESSAGE_ID,
      reason: 'location',
      channel: 'linkedin',
      letter: '0',
    })
  })

  it('puts the chosen reason in the link', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    await choose(reasonSelect(host), 'stack')
    expect(reasonSelect(host).value).toBe('stack')
    expect(declineLink(host).query.reason).toBe('stack')
    expect(declineLink(host).query.note).toBeUndefined()
  })

  it('asks for a written reason on "Other" and keeps Decline off until there is one', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    await choose(reasonSelect(host), 'other')
    const note = noteInput(host)!
    expect(note.placeholder).toBe('Reason (required)')
    expect(host.querySelector('a.btn')).toBeNull()
    expect(host.querySelector('span.btn.disabled')?.textContent).toBe('Decline')

    await type(note, '   ')
    expect(host.querySelector('a.btn')).toBeNull()

    await type(note, '  Contract is too short  ')
    expect(host.querySelector('span.btn.disabled')).toBeNull()
    expect(declineLink(host).query).toMatchObject({ reason: 'other', note: 'Contract is too short', letter: '0' })
  })

  it('drops the written reason again when a canned reason is picked', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    await choose(reasonSelect(host), 'other')
    await type(noteInput(host)!, 'Contract is too short')
    await choose(reasonSelect(host), 'location')
    expect(noteInput(host)).toBeNull()
    expect(declineLink(host).query.note).toBeUndefined()
    expect(declineLink(host).query.reason).toBe('location')
  })

  it('tells the page the pitch was closed when Decline is clicked', async () => {
    const onClosed = vi.fn()
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} onClosed={onClosed} />)
    await click(findButton(host, 'Decline')!)
    expect(onClosed).toHaveBeenCalledTimes(1)
    // The link itself still fires: the decline-lead helper does the write.
    expect(followed).toHaveLength(1)
    expect(followed[0]).toMatch(/^declinelead:\/\/decline\?/)
  })

  it('still works as a plain link when nothing listens for the close', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    await click(findButton(host, 'Decline')!)
    expect(followed).toEqual([
      `declinelead://decline?message_id=${encodeURIComponent(MESSAGE_ID)}&reason=location&channel=linkedin&letter=0`,
    ])
  })

  it('has nothing to decline with when the page sent no reasons', async () => {
    const { host } = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={[]} />)
    expect(reasonSelect(host).options).toHaveLength(0)
    expect(host.querySelector('a.btn')).toBeNull()
    expect(host.querySelector('span.btn.disabled')?.textContent).toBe('Decline')
  })

  it('falls back to the first reason when the list changes under the chosen one', async () => {
    const view = await mount(<UnmatchedDecline messageId={MESSAGE_ID} reasons={REASONS} />)
    await choose(reasonSelect(view.host), 'stack')
    await view.rerender(<UnmatchedDecline messageId={MESSAGE_ID} reasons={[REASONS[0], REASONS[2]]} />)
    expect(reasonSelect(view.host).value).toBe('location')
    expect(declineLink(view.host).query.reason).toBe('location')
  })
})
