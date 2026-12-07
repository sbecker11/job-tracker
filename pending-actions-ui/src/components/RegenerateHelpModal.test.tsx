import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RegenerateHelpModal } from './RegenerateHelpModal'
import { button, cleanup, click, mount } from '../testing/dom'

async function pressOnWindow(key: string): Promise<void> {
  await act(async () => {
    window.dispatchEvent(new KeyboardEvent('keydown', { key }))
  })
}

afterEach(() => {
  cleanup()
})

describe('RegenerateHelpModal', () => {
  it('is a labelled dialog that says what Regenerates does and does not do', async () => {
    const { host } = await mount(<RegenerateHelpModal onClose={() => {}} />)
    const dialog = host.querySelector('[role="dialog"]')!
    expect(dialog.getAttribute('aria-modal')).toBe('true')
    const heading = host.querySelector(`#${dialog.getAttribute('aria-labelledby')}`)
    expect(heading?.textContent).toBe('What Regenerates does')
    expect(dialog.querySelector('.hint-line')?.textContent).toMatch(
      /dashboard refresh, not a full hourly cycle — no inbox triage, no\s+LLM scoring, no package generation, no send\./,
    )
  })

  it('lists the steps in the order they run, each with an explanation', async () => {
    const { host } = await mount(<RegenerateHelpModal onClose={() => {}} />)
    const steps = [...host.querySelectorAll('ol.cycle-steps-list > li')]
    expect(steps.map((li) => li.querySelector('.cycle-step-title')?.textContent)).toEqual([
      'Launch RefreshPending',
      'Rescore new leads (rule-based)',
      'Heal applied CRM',
      'Promote unmatched LinkedIn pitches',
      'Bucket leads and count packages',
      'Draft qualifying replies',
      'Read schedule health',
      'Write snapshots',
      'Reload this tab',
    ])
    for (const li of steps) {
      expect(li.querySelector('.cycle-step-detail')?.textContent?.length).toBeGreaterThan(20)
    }
    expect(steps[0].querySelector('.cycle-step-detail')?.textContent).toContain('refreshpending://run?no_open=1')
    expect(steps[5].querySelector('.cycle-step-detail')?.textContent).toContain('Never sends mail.')
  })

  it('closes on the ✕ button', async () => {
    const onClose = vi.fn()
    const { host } = await mount(<RegenerateHelpModal onClose={onClose} />)
    const close = button(host, '✕')
    expect(close.getAttribute('aria-label')).toBe('Close')
    await click(close)
    expect(onClose).toHaveBeenCalled()
  })

  it('closes on a click outside the dialog, not on a click inside it', async () => {
    const onClose = vi.fn()
    const { host } = await mount(<RegenerateHelpModal onClose={onClose} />)
    await click(host.querySelector('.cycle-step-title')!)
    await click(host.querySelector('.modal-dialog')!)
    expect(onClose).not.toHaveBeenCalled()
    await click(host.querySelector('.modal-backdrop')!)
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('closes on Escape and ignores other keys', async () => {
    const onClose = vi.fn()
    await mount(<RegenerateHelpModal onClose={onClose} />)
    await pressOnWindow('Enter')
    await pressOnWindow('a')
    expect(onClose).not.toHaveBeenCalled()
    await pressOnWindow('Escape')
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('stops listening for Escape once it is gone', async () => {
    const onClose = vi.fn()
    const { unmount } = await mount(<RegenerateHelpModal onClose={onClose} />)
    unmount()
    await pressOnWindow('Escape')
    expect(onClose).not.toHaveBeenCalled()
  })

  it('calls the newest onClose after the page passes a different one', async () => {
    const first = vi.fn()
    const second = vi.fn()
    const { rerender } = await mount(<RegenerateHelpModal onClose={first} />)
    await rerender(<RegenerateHelpModal onClose={second} />)
    await pressOnWindow('Escape')
    expect(first).not.toHaveBeenCalled()
    expect(second).toHaveBeenCalledTimes(1)
  })
})
