import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ClarifyQueue } from './ClarifyQueue'
import { SendResumeQueue } from './SendResumeQueue'
import { StagePipeline } from './StagePipeline'
import { WaitQueue } from './WaitQueue'
import { OFFICE_URL, SERVER_URL, button, cleanup, click, findButton, mount, setPageUrl } from '../testing/dom'
import { THREAD_URL, clarifyItem, sendResumeItem, waitItem } from '../testing/fixtures'
import type { PipelineStage } from '../types'

const GMAIL_URL = 'https://mail.google.com/mail/u/0/#all/test-message-01'

const realClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')

/** Swap in a clipboard that records what was copied. */
function fakeClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
  return writeText
}

function cards(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll<HTMLElement>('article.action-card')]
}

function text(root: ParentNode, selector: string): string {
  return root.querySelector(selector)?.textContent?.replace(/\s+/g, ' ').trim() ?? ''
}

beforeEach(() => {
  setPageUrl(OFFICE_URL)
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  if (realClipboard) Object.defineProperty(navigator, 'clipboard', realClipboard)
  else delete (navigator as { clipboard?: unknown }).clipboard
})

describe('ClarifyQueue', () => {
  it('says there is nothing to clarify when the list is empty', async () => {
    const { host } = await mount(<ClarifyQueue items={[]} />)
    expect(host.textContent).toBe('Nothing to clarify — no replyable recruiter threads waiting.')
    expect(cards(host)).toHaveLength(0)
  })

  it('shows who wrote, the role, the channel, the contact count and the drafted reply', async () => {
    const { host } = await mount(
      <ClarifyQueue
        items={[
          clarifyItem({
            draftReply: 'Hi Pat,\n\nCould you share the rate?',
            actionHint: 'Ask for the rate before deciding.',
            contactAttempts: 3,
            ageDays: 5,
          }),
        ]}
      />,
    )
    const [card] = cards(host)
    expect(text(card, '.who')).toBe('Pat Example')
    expect(text(card, '.action-card-head .meta')).toBe('Acme / Data Engineer')
    expect(text(card, '.channel-badge')).toBe('LinkedIn')
    expect(text(card, '.badges .meta')).toBe('3× contact · 5d')
    expect(text(card, '.hint-line')).toBe('Ask for the rate before deciding.')
    expect(card.querySelector('pre.draft')?.textContent).toBe('Hi Pat,\n\nCould you share the rate?')
  })

  it('falls back to the subject, then to placeholders, when the lead has no names yet', async () => {
    const { host } = await mount(
      <ClarifyQueue
        items={[
          clarifyItem({
            kind: 'unmatched',
            recruiterName: '',
            company: '',
            title: '',
            normalizedKey: undefined,
            messageId: 'msg-1',
            subject: 'Contract role in Lehi',
          }),
          clarifyItem({
            kind: 'unmatched',
            recruiterName: undefined,
            company: undefined,
            title: undefined,
            normalizedKey: undefined,
            messageId: 'msg-2',
          }),
        ]}
      />,
    )
    const [withSubject, bare] = cards(host)
    expect(text(withSubject, '.who')).toBe('(recruiter)')
    expect(text(withSubject, '.action-card-head .meta')).toBe('Contract role in Lehi')
    expect(text(bare, '.action-card-head .meta')).toBe('(role TBD)')
    expect(bare.querySelector('.hint-line')).toBeNull()
  })

  it('copies the drafted reply and shows Copied for a moment', async () => {
    const writeText = fakeClipboard()
    const { host } = await mount(
      <ClarifyQueue
        items={[
          clarifyItem({ draftReply: 'Hi Pat, yes please.' }),
          clarifyItem({ normalizedKey: 'globex::sre', company: 'Globex', title: 'SRE', draftReply: 'Hi Sam.' }),
        ]}
      />,
    )
    vi.useFakeTimers()
    const [first, second] = cards(host)
    await click(button(first, 'Copy reply'))

    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith('Hi Pat, yes please.')
    expect(findButton(first, 'Copied')).toBeDefined()
    // Only the card that was copied changes its button.
    expect(findButton(second, 'Copy reply')).toBeDefined()

    await act(async () => {
      vi.advanceTimersByTime(1500)
    })
    expect(findButton(first, 'Copied')).toBeUndefined()
    expect(findButton(first, 'Copy reply')).toBeDefined()
  })

  it('copies an empty string when there is no draft', async () => {
    const writeText = fakeClipboard()
    const { host } = await mount(<ClarifyQueue items={[clarifyItem({ draftReply: undefined })]} />)
    await click(button(host, 'Copy reply'))
    expect(writeText).toHaveBeenCalledWith('')
  })

  it('still copies for a pitch that has no id, key or subject at all', async () => {
    const writeText = fakeClipboard()
    const { host } = await mount(
      <ClarifyQueue
        items={[clarifyItem({ kind: 'unmatched', normalizedKey: undefined, draftReply: 'Hi there.' })]}
      />,
    )
    // Found by position, not by label: with no id the button already reads "Copied" before any click.
    await click(host.querySelector('.actions button')!)
    expect(writeText).toHaveBeenCalledWith('Hi there.')
    expect(host.querySelector('pre.draft')?.textContent).toBe('Hi there.')
  })

  it('links to the thread and opens the Gmail copy to read it', async () => {
    const { host } = await mount(
      <ClarifyQueue items={[clarifyItem({ threadUrl: THREAD_URL, gmailUrl: GMAIL_URL })]} />,
    )
    const thread = button(host, 'Open thread') as HTMLAnchorElement
    expect(thread.getAttribute('href')).toBe(THREAD_URL)
    expect(thread.target).toBe('_blank')
    const gmail = button(host, 'Open in Gmail') as HTMLAnchorElement
    expect(gmail.tagName).toBe('A')
    expect(gmail.getAttribute('href')).toBe(GMAIL_URL)
    // The channel badge opens the same Gmail copy.
    expect(host.querySelector('a.channel-badge')?.getAttribute('href')).toBe(GMAIL_URL)
  })

  it('greys out Open in Gmail when there is neither a Gmail link nor a thread', async () => {
    const { host } = await mount(<ClarifyQueue items={[clarifyItem()]} />)
    const disabled = button(host, 'Open in Gmail')
    expect(disabled.tagName).toBe('SPAN')
    expect(disabled.className).toBe('btn disabled')
    expect(findButton(host, 'Open thread')).toBeUndefined()
  })

  it('leaves Open in Gmail out when only the thread link exists', async () => {
    const { host } = await mount(<ClarifyQueue items={[clarifyItem({ threadUrl: THREAD_URL })]} />)
    expect(findButton(host, 'Open thread')).toBeDefined()
    expect(findButton(host, 'Open in Gmail')).toBeUndefined()
  })

  it('builds the dismiss link from the lead key, or from the message for an unmatched pitch', async () => {
    const { host } = await mount(
      <ClarifyQueue
        items={[
          clarifyItem({ messageId: 'msg 7' }),
          clarifyItem({ kind: 'unmatched', normalizedKey: undefined, messageId: 'msg-8' }),
          clarifyItem({ kind: 'lead', normalizedKey: undefined, replyId: 'reply-9' }),
        ]}
      />,
    )
    const hrefs = cards(host).map((card) => button(card, 'Dismiss / marked replied').getAttribute('href'))
    expect(hrefs).toEqual([
      'dlr://dismiss?kind=lead&key=acme%3A%3Adata%20engineer&message_id=msg%207',
      'dlr://dismiss?kind=unmatched&message_id=msg-8',
      'dlr://dismiss?kind=lead',
    ])
  })
})

describe('SendResumeQueue', () => {
  it('says nothing is waiting when the list is empty', async () => {
    const { host } = await mount(<SendResumeQueue items={[]} />)
    expect(host.textContent).toBe('No résumé-send actions waiting.')
  })

  it('counts the packages that are ready and the ones still to generate', async () => {
    const { host } = await mount(
      <SendResumeQueue
        items={[
          sendResumeItem({ packageReady: true }),
          sendResumeItem({ normalizedKey: 'initech::sre', company: 'Initech', title: 'SRE', packageReady: false }),
        ]}
      />,
    )
    expect(text(host, '.card-list > .hint-line')).toBe('1 package ready to send · 1 still need generation on disk')
  })

  it('uses the plural and drops the missing count when every package is ready', async () => {
    const { host } = await mount(
      <SendResumeQueue
        items={[
          sendResumeItem({ packageReady: true }),
          sendResumeItem({ normalizedKey: 'initech::sre', company: 'Initech', title: 'SRE', packageReady: true }),
        ]}
      />,
    )
    expect(text(host, '.card-list > .hint-line')).toBe('2 packages ready to send')
  })

  it('shows no summary line when no package is ready', async () => {
    const { host } = await mount(<SendResumeQueue items={[sendResumeItem({ packageReady: false })]} />)
    expect(host.querySelector('.card-list > .hint-line')).toBeNull()
    expect(cards(host)).toHaveLength(1)
  })

  it('describes each card: role, why it is here, whether the documents exist, channel and age', async () => {
    const { host } = await mount(
      <SendResumeQueue
        items={[
          sendResumeItem({ resumeRequested: true, packageReady: true, actionHint: 'Send today.', gmailUrl: GMAIL_URL }),
          sendResumeItem({
            normalizedKey: 'initech::sre',
            company: 'Initech',
            title: 'SRE',
            channel: 'linkedin',
            contactAttempts: 2,
            ageDays: 7,
          }),
        ]}
      />,
    )
    const [asked, waiting] = cards(host)
    expect(text(asked, '.who')).toBe('Globex — ML Engineer')
    expect(text(asked, '.action-card-head .meta')).toBe('Recruiter asked for résumé · docs on disk')
    expect(text(asked, '.badges .meta')).toBe('1× · 4d')
    expect(text(asked, '.hint-line')).toBe('Send today.')
    const badge = asked.querySelector<HTMLAnchorElement>('a.channel-badge')!
    expect(badge.textContent).toBe('Email')
    expect(badge.getAttribute('href')).toBe(GMAIL_URL)

    expect(text(waiting, '.who')).toBe('Initech — SRE')
    expect(text(waiting, '.action-card-head .meta')).toBe('Package ready for recruiter · generate package first')
    expect(text(waiting, '.badges .meta')).toBe('2× · 7d')
    expect(text(waiting, 'span.channel-badge')).toBe('LinkedIn')
    expect(waiting.querySelector('.hint-line')).toBeNull()
  })

  it('links to the package folder on the file share and to the posting', async () => {
    const { host } = await mount(
      <SendResumeQueue
        items={[
          sendResumeItem({ folderPath: 'Globex/ML Engineer', applyUrl: 'https://jobs.globex.example/ml-engineer' }),
        ]}
      />,
    )
    expect(button(host, 'Open package folder').getAttribute('href')).toBe(
      'smb://mini1.local/Resumes/2026/Globex/ML%20Engineer',
    )
    const apply = button(host, 'Apply URL') as HTMLAnchorElement
    expect(apply.getAttribute('href')).toBe('https://jobs.globex.example/ml-engineer')
    expect(apply.target).toBe('_blank')
  })

  it('opens the package folder with the local helper when the browser is on the server Mac', async () => {
    setPageUrl(SERVER_URL)
    const { host } = await mount(<SendResumeQueue items={[sendResumeItem({ folderPath: 'Globex/ML Engineer' })]} />)
    expect(button(host, 'Open package folder').getAttribute('href')).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Globex/ML Engineer')}`,
    )
  })

  it('shows neither link when the lead has no folder and no posting, and a dead link for a folder outside the share', async () => {
    const { host } = await mount(
      <SendResumeQueue
        items={[
          sendResumeItem(),
          sendResumeItem({ normalizedKey: 'initech::sre', company: 'Initech', title: 'SRE', folderPath: '/tmp/elsewhere' }),
        ]}
      />,
    )
    const [plain, outside] = cards(host)
    expect(findButton(plain, 'Open package folder')).toBeUndefined()
    expect(findButton(plain, 'Apply URL')).toBeUndefined()
    expect(button(outside, 'Open package folder').getAttribute('href')).toBe('#')
  })
})

describe('WaitQueue', () => {
  it('says nothing is waiting when the list is empty', async () => {
    const { host } = await mount(<WaitQueue items={[]} />)
    expect(host.textContent).toBe('Nothing waiting on a recruiter reply.')
  })

  it('shows how long each lead has waited, its status, channel and contact count', async () => {
    const { host } = await mount(
      <WaitQueue
        items={[
          waitItem({ status: 'applied', actionHint: 'Follow up on Friday.', gmailUrl: GMAIL_URL }),
          waitItem({ normalizedKey: 'hooli::sre', company: 'Hooli', title: 'SRE', waitingDays: 1, contactAttempts: 4 }),
        ]}
      />,
    )
    const [first, second] = cards(host)
    expect(text(first, '.who')).toBe('Initech — Platform Engineer')
    expect(text(first, '.action-card-head .meta')).toBe('Waiting 6d · status applied')
    expect(text(first, '.badges .meta')).toBe('2× contact')
    expect(text(first, '.hint-line')).toBe('Follow up on Friday.')
    expect(first.querySelector('a.channel-badge')?.getAttribute('href')).toBe(GMAIL_URL)

    expect(text(second, '.action-card-head .meta')).toBe('Waiting 1d · status —')
    expect(text(second, '.badges .meta')).toBe('4× contact')
    expect(second.querySelector('.hint-line')).toBeNull()
    expect(text(second, 'span.channel-badge')).toBe('Email')
  })
})

describe('StagePipeline', () => {
  const STAGES: PipelineStage[] = [
    { id: 'clarify', label: 'Clarify', action: 'Reply to recruiter', count: 3 },
    { id: 'send_resume', label: 'Send résumé', action: 'Send package', count: 0 },
    { id: 'decide_apply', label: 'Decide / apply', action: 'Pursue or skip', count: 12 },
  ]

  function steps(host: HTMLElement): HTMLButtonElement[] {
    return [...host.querySelectorAll<HTMLButtonElement>('button.pipeline-step')]
  }

  it('shows each stage with its label, count and action, in order', async () => {
    const { host } = await mount(<StagePipeline stages={STAGES} active="clarify" onSelect={() => {}} />)
    expect(host.querySelector('nav')?.getAttribute('aria-label')).toBe('Lead workflow stages')
    expect(
      steps(host).map((step) => [
        text(step, '.pipeline-label'),
        text(step, '.pipeline-count'),
        text(step, '.pipeline-action'),
      ]),
    ).toEqual([
      ['Clarify', '3', 'Reply to recruiter'],
      ['Send résumé', '0', 'Send package'],
      ['Decide / apply', '12', 'Pursue or skip'],
    ])
    // An arrow between stages, none before the first.
    expect(host.querySelectorAll('.pipeline-arrow')).toHaveLength(2)
    expect(host.querySelector('.pipeline-step-wrap')?.querySelector('.pipeline-arrow')).toBeNull()
  })

  it('marks the active stage and the stages with nothing in them', async () => {
    const { host, rerender } = await mount(<StagePipeline stages={STAGES} active="clarify" onSelect={() => {}} />)
    expect(steps(host).map((step) => step.className)).toEqual([
      'pipeline-step active',
      'pipeline-step empty',
      'pipeline-step',
    ])
    await rerender(<StagePipeline stages={STAGES} active="send_resume" onSelect={() => {}} />)
    expect(steps(host).map((step) => step.className)).toEqual([
      'pipeline-step',
      'pipeline-step active empty',
      'pipeline-step',
    ])
  })

  it('reports the stage that was clicked', async () => {
    const onSelect = vi.fn()
    const { host } = await mount(<StagePipeline stages={STAGES} active="clarify" onSelect={onSelect} />)
    await click(steps(host)[2])
    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenCalledWith('decide_apply')
  })

  it('renders an empty bar when there are no stages', async () => {
    const { host } = await mount(<StagePipeline stages={[]} active="clarify" onSelect={() => {}} />)
    expect(steps(host)).toHaveLength(0)
  })
})
