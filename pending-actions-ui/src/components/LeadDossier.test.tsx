import { afterEach, describe, expect, it, vi } from 'vitest'
import { LeadDossier } from './LeadDossier'
import { button, cleanup, click, findButton, mount } from '../testing/dom'
import { THREAD_URL } from '../testing/fixtures'
import type { ContactPriorityItem } from '../priorityQueue'

function item(over: Partial<ContactPriorityItem> = {}): ContactPriorityItem {
  return {
    id: 'acme::data engineer',
    kind: 'lead',
    stage: 'clarify',
    company: 'Acme',
    title: 'Data Engineer',
    normalizedKey: 'acme::data engineer',
    recruiterName: 'Pat Example',
    ageDays: 2,
    contactAttempts: 1,
    ...over,
  }
}

/** The facts list as { label: value }. */
function facts(host: HTMLElement): Record<string, string> {
  const out: Record<string, string> = {}
  for (const row of host.querySelectorAll('.dossier-facts > div')) {
    out[row.querySelector('dt')!.textContent!] = row.querySelector('dd')!.textContent!
  }
  return out
}

function fact(host: HTMLElement, label: string): HTMLElement {
  const row = [...host.querySelectorAll('.dossier-facts > div')].find((d) => d.querySelector('dt')?.textContent === label)
  if (!row) throw new Error(`no "${label}" fact`)
  return row.querySelector('dd')!
}

async function dossier(over: Partial<ContactPriorityItem> = {}) {
  return mount(<LeadDossier item={item(over)} primaryReplyHref={null} primaryReplyLabel="Reply" />)
}

afterEach(() => {
  cleanup()
})

describe('LeadDossier', () => {
  it('fills the facts with what is known about the lead', async () => {
    const { host } = await dossier({
      initiation: 'Recruiter InMail',
      recruiterEmail: 'pat@acme.example',
      recruiterPhone: '555-0101',
      replyVia: 'linkedin',
      packageReady: true,
      draftFitOk: true,
      draftFitNote: 'Draft answers their last question.',
    })
    expect(facts(host)).toEqual({
      'Started as': 'Recruiter InMail',
      'Write to': 'Pat Example · pat@acme.example · 555-0101',
      'Reply via': 'Continue LinkedIn thread',
      Package: 'Ready',
      'Draft vs history': 'Draft answers their last question.',
    })
    expect(fact(host, 'Draft vs history').className).toBe('')
  })

  it('says so when nothing is known', async () => {
    const { host } = await dossier({ recruiterName: '' })
    expect(facts(host)).toEqual({
      'Started as': 'Unknown',
      'Write to': 'No contact on file',
      'Reply via': 'Channel unclear',
      Package: 'Unknown',
      'Draft vs history': 'No draft check.',
    })
  })

  it('names the way to reply for each channel', async () => {
    const { host, rerender } = await dossier({ replyVia: 'email' })
    expect(fact(host, 'Reply via').textContent).toBe('Follow up by email')
    await rerender(<LeadDossier item={item({ replyVia: 'phone' })} primaryReplyHref={null} primaryReplyLabel="Reply" />)
    expect(fact(host, 'Reply via').textContent).toBe('Call')
    await rerender(<LeadDossier item={item({ replyVia: 'unknown' })} primaryReplyHref={null} primaryReplyLabel="Reply" />)
    expect(fact(host, 'Reply via').textContent).toBe('Channel unclear')
  })

  it('says the package is not on disk when it has not been generated', async () => {
    const { host } = await dossier({ packageReady: false })
    expect(fact(host, 'Package').textContent).toBe('Not on disk')
  })

  it('flags a draft that does not fit the history', async () => {
    const { host } = await dossier({ draftFitOk: false, draftFitNote: 'Draft repeats a question they answered.' })
    const draft = fact(host, 'Draft vs history')
    expect(draft.textContent).toBe('Draft repeats a question they answered.')
    expect(draft.className).toBe('dossier-warn')
  })

  it('adds a Meeting warning only when a meeting was missed', async () => {
    const { host, rerender } = await dossier()
    expect(Object.keys(facts(host))).not.toContain('Meeting')
    await rerender(
      <LeadDossier
        item={item({ missedMeetingNote: 'Call on Tuesday 2pm was not confirmed.' })}
        primaryReplyHref={null}
        primaryReplyLabel="Reply"
      />,
    )
    const meeting = fact(host, 'Meeting')
    expect(meeting.textContent).toBe('Call on Tuesday 2pm was not confirmed.')
    expect(meeting.className).toBe('dossier-warn')
  })

  it('shows no reply row when there is neither a reply link nor a way to mark it done', async () => {
    const { host } = await dossier()
    expect(host.querySelector('.dossier-reply')).toBeNull()
  })

  it('links the reply button to the thread in a new tab', async () => {
    const { host } = await mount(
      <LeadDossier item={item()} primaryReplyHref={THREAD_URL} primaryReplyLabel="Open LinkedIn thread" />,
    )
    const reply = button(host, 'Open LinkedIn thread') as HTMLAnchorElement
    expect(reply.getAttribute('href')).toBe(THREAD_URL)
    expect(reply.target).toBe('_blank')
    expect(findButton(host, 'Mark done')).toBeUndefined()
  })

  it('marks the lead done when Mark done is clicked', async () => {
    const onDismiss = vi.fn()
    const { host } = await mount(
      <LeadDossier item={item()} primaryReplyHref={null} primaryReplyLabel="Reply" onDismiss={onDismiss} />,
    )
    expect(findButton(host, 'Reply')).toBeUndefined()
    const done = button(host, 'Mark done') as HTMLButtonElement
    expect(done.disabled).toBe(false)
    await click(done)
    expect(onDismiss).toHaveBeenCalledTimes(1)
  })

  it('shows Marking done… and blocks a second click while the dismiss is running', async () => {
    const onDismiss = vi.fn()
    const { host } = await mount(
      <LeadDossier
        item={item()}
        primaryReplyHref={THREAD_URL}
        primaryReplyLabel="Reply"
        onDismiss={onDismiss}
        dismissing
        dismissBusy
      />,
    )
    const busy = button(host, 'Marking done…') as HTMLButtonElement
    expect(busy.disabled).toBe(true)
    expect(findButton(host, 'Mark done')).toBeUndefined()
    expect(findButton(host, 'Reply')).toBeDefined()
  })

  it('says there are no stored messages when the history is empty', async () => {
    const { host } = await dossier()
    expect(host.querySelector('.dossier-history h3')?.textContent).toBe('Recent history')
    expect(host.querySelector('.dossier-history .hint-line')?.textContent).toBe('No stored messages yet.')
    expect(host.querySelector('.dossier-history ol')).toBeNull()
  })

  it('lists recent messages with direction, time and summary, and placeholders for what is missing', async () => {
    const { host } = await dossier({
      lastComms: [
        { at: '2026-11-03 10:00', direction: 'inbound', summary: 'Asked for a call this week.' },
        { direction: 'outbound', summary: 'Offered Thursday.' },
        {},
      ],
    })
    const rows = [...host.querySelectorAll('.dossier-history ol > li')].map((li) =>
      [...li.querySelectorAll('span')].map((s) => s.textContent),
    )
    expect(rows).toEqual([
      ['inbound', '2026-11-03 10:00', 'Asked for a call this week.'],
      ['outbound', 'Offered Thursday.'],
      ['?', '(no text)'],
    ])
    expect(host.querySelector('.dossier-history .hint-line')).toBeNull()
  })

  it('links to the full history export for the lead', async () => {
    const { host } = await dossier({ company: 'Acme & Sons', title: 'Data Engineer' })
    expect(button(host, 'Full history').getAttribute('href')).toBe(
      '/api/view-comms?company=Acme%20%26%20Sons&title=Data%20Engineer&key=acme%3A%3Adata%20engineer',
    )
  })

  it('has no full-history link for a pitch with no company or title yet', async () => {
    const { host, rerender } = await dossier({ company: '', title: 'Data Engineer' })
    expect(findButton(host, 'Full history')).toBeUndefined()
    await rerender(
      <LeadDossier item={item({ company: 'Acme', title: '' })} primaryReplyHref={null} primaryReplyLabel="Reply" />,
    )
    expect(findButton(host, 'Full history')).toBeUndefined()
  })
})
