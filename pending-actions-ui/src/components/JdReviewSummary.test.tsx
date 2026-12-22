import { afterEach, describe, expect, it } from 'vitest'
import { JdReviewSummary } from './JdReviewSummary'
import { cleanup, mount } from '../testing/dom'
import type { JdReview } from '../types'

afterEach(cleanup)

async function show(review?: JdReview | null): Promise<HTMLElement> {
  return (await mount(<JdReviewSummary review={review} />)).host
}

describe('JdReviewSummary (CARD-22)', () => {
  it('renders nothing without a review', async () => {
    expect((await show()).querySelector('.jd-review-summary')).toBeNull()
    expect((await show(null)).querySelector('.jd-review-summary')).toBeNull()
  })

  it('says when there is no job description', async () => {
    expect((await show({ source: 'none' })).textContent).toContain('no job description on file yet')
  })

  it('shows the rule-based score until the full review runs', async () => {
    const host = (await show({ source: 'rules', verdict: 'pursue', matchPct: 75.9 }))
    const verdict = host.querySelector('.jd-review-verdict')!
    expect(verdict.textContent).toBe('Pursue')
    expect(verdict.classList.contains('pursue')).toBe(true)
    expect(host.textContent).toContain('76% rule-based match')
    expect(host.textContent).toContain('full review not run yet')
  })

  it('shows the full review: verdict, match, summary, concerns and gaps', async () => {
    const host = (await show({
      source: 'llm',
      verdict: 'review',
      matchPct: 86,
      ruleMatchPct: 75.9,
      summary: 'Healthcare billing company hiring a Python and dbt engineer.',
      concerns: [
        { check: 'Onsite in Salt Lake City', status: 'fail' },
        { check: 'Compensation floor', status: 'warning' },
      ],
      gaps: ['FHIR', 'BigQuery / GCP'],
      moreGaps: 2,
    }))
    expect(host.querySelector('.jd-review-verdict')!.className).toBe('jd-review-verdict review')
    expect(host.textContent).toContain('86% match')
    expect(host.textContent).toContain('rule-based 76%')
    expect(host.textContent).toContain('Healthcare billing company')
    expect(host.textContent).toContain('Concerns: Dealbreaker: Onsite in Salt Lake City; Compensation floor')
    expect([...host.querySelectorAll('.jd-review-fail')].map((e) => e.textContent)).toEqual([
      'Dealbreaker: Onsite in Salt Lake City',
    ])
    expect(host.textContent).toContain('Gaps: FHIR; BigQuery / GCP (+2 more)')
  })

  it('handles a review with no lists, summary or known verdict', async () => {
    const host = (await show({ source: 'llm', verdict: 'hold' }))
    expect(host.querySelector('.jd-review-verdict')!.textContent).toBe('hold')
    expect(host.textContent).toContain('0% match')
    expect(host.textContent).toContain('Gaps: none listed')
    expect(host.textContent).not.toContain('Concerns:')
  })

  it('labels a missing verdict', async () => {
    expect((await show({ source: 'rules' })).querySelector('.jd-review-verdict')!.textContent).toBe('No verdict')
  })
})
