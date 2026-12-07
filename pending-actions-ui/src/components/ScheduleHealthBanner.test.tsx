import { act } from 'react'
import { afterEach, describe, expect, it } from 'vitest'
import { ScheduleHealthBanner } from './ScheduleHealthBanner'
import { button, cleanup, click, mount } from '../testing/dom'
import type { CycleStepTiming } from '../types'

const NOW = Date.parse('2026-11-05T12:00:00Z')

afterEach(() => {
  cleanup()
})

function stepTimes(host: HTMLElement): Record<string, string> {
  const out: Record<string, string> = {}
  for (const li of host.querySelectorAll('.cycle-steps-list li')) {
    out[li.querySelector('.cycle-step-title')!.textContent!] = li.querySelector('.cycle-step-time')!.textContent!
  }
  return out
}

describe('ScheduleHealthBanner', () => {
  it('shows a live "ago" clock when the schedule is healthy', async () => {
    const { host, rerender } = await mount(
      <ScheduleHealthBanner level="ok" summary="Last successful cycle 3 minutes ago." lastOkAtIso="2026-11-05T10:58:55Z" nowMs={NOW} />,
    )
    const banner = host.querySelector('.banner')!
    expect(banner.className).toBe('banner health-ok')
    expect(banner.textContent).toBe('Last successful cycle 01:01:05 ago.')
    await rerender(
      <ScheduleHealthBanner level="ok" summary="Last successful cycle 3 minutes ago." lastOkAtIso="2026-11-05T10:58:55Z" nowMs={NOW + 2_000} />,
    )
    expect(host.querySelector('.banner')!.textContent).toBe('Last successful cycle 01:01:07 ago.')
  })

  it('keeps the server wording when halted, or when the last-ok time is missing or unreadable', async () => {
    const halted = await mount(
      <ScheduleHealthBanner level="halted" summary="HALTED since 09:00 — restart the schedule." lastOkAtIso="2026-11-05T08:00:00Z" nowMs={NOW} />,
    )
    expect(halted.host.querySelector('.banner')!.className).toBe('banner health-halted')
    expect(halted.host.textContent).toBe('HALTED since 09:00 — restart the schedule.')
    expect(halted.host.querySelector('button')).toBeNull()

    const noTime = await mount(<ScheduleHealthBanner level="ok" summary="Schedule looks fine." nowMs={NOW} />)
    expect(noTime.host.textContent).toBe('Schedule looks fine.')
    const badTime = await mount(<ScheduleHealthBanner summary="No data yet." lastOkAtIso="not a time" nowMs={NOW} />)
    expect(badTime.host.querySelector('.banner')!.className).toBe('banner health-info')
    expect(badTime.host.textContent).toBe('No data yet.')
  })

  it('opens the step list from the word "cycle", with each step\'s time from the last run', async () => {
    const cycleSteps: CycleStepTiming[] = [
      { title: 'comms-migration: classify recruiting_funnel (live)', seconds: 0.4, status: 'ok' },
      { title: 'job-tracker: triage_recruiter_inbox (live, LLM fallback default-on)', seconds: 42.25, status: 'ok' },
      { title: 'job-tracker: scan_communications', seconds: 185, status: 'failed' },
      { title: 'job-tracker: triage_imap_inbox', seconds: 600, status: 'timed_out' },
      { title: 'job-tracker: process_awaiting_llm_review', seconds: null, status: 'incomplete' },
      { title: 'job-tracker: resync_labels', seconds: null, status: 'ok' },
    ]
    const { host } = await mount(
      <ScheduleHealthBanner level="stale" summary="Last cycle finished 3 hours ago." cycleSteps={cycleSteps} nowMs={NOW} />,
    )
    expect(host.querySelector('[role="dialog"]')).toBeNull()
    await click(button(host, 'cycle'))

    const dialog = host.querySelector('[role="dialog"]')!
    expect(dialog.getAttribute('aria-label')).toBe('Recruiting-automation cycle steps')
    expect(dialog.textContent).not.toContain('(none found yet)')
    expect(stepTimes(host)).toEqual({
      'Classify — recruiting_funnel': '<1s',
      'Triage recruiter inbox': '42.3s',
      'Scan communications': '3m 5s (failed)',
      'Triage IMAP inbox (Spexture)': '10m 0s (timed out)',
      'Process awaiting LLM review': 'still running…',
      'Resync labels': '—',
      'Render pending actions': '—',
      'Render contacts': '—',
    })
    const classes = [...host.querySelectorAll('.cycle-steps-list li')].map((li) => li.className)
    expect(classes).toEqual(['', '', 'cycle-step-failed', 'cycle-step-timed_out', 'cycle-step-incomplete', '', '', ''])
  })

  it('says so when no cycle log was found, and closes by button, backdrop or Escape', async () => {
    const { host } = await mount(<ScheduleHealthBanner level="stale" summary="No cycle has run yet." nowMs={NOW} />)

    await click(button(host, 'cycle'))
    expect(host.querySelector('[role="dialog"]')!.textContent).toContain('(none found yet)')
    // A click inside the dialog does not close it.
    await click(host.querySelector('.modal-dialog h2')!)
    expect(host.querySelector('[role="dialog"]')).not.toBeNull()
    await click(host.querySelector('[aria-label="Close"]')!)
    expect(host.querySelector('[role="dialog"]')).toBeNull()

    await click(button(host, 'cycle'))
    await click(host.querySelector('.modal-backdrop')!)
    expect(host.querySelector('[role="dialog"]')).toBeNull()

    await click(button(host, 'cycle'))
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'a' }))
    })
    expect(host.querySelector('[role="dialog"]')).not.toBeNull()
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    })
    expect(host.querySelector('[role="dialog"]')).toBeNull()
  })
})
