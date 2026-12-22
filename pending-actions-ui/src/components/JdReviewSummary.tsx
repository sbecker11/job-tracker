import type { JdReview } from '../types'

const VERDICT_LABEL: Record<string, string> = { pursue: 'Pursue', review: 'Review', pass: 'Pass' }

function verdictLabel(verdict?: string): string {
  return VERDICT_LABEL[verdict || ''] || verdict || 'No verdict'
}

function pct(value?: number): string {
  return `${Math.round(value ?? 0)}%`
}

/** CARD-22: what the stored JD review says, in a few lines, above Manage
 * lead's "Take action" selector. The wording of each field is decided by
 * the backend (pipeline/jd_review_summary.py); this only lays it out. */
export function JdReviewSummary({ review }: { review?: JdReview | null }) {
  if (!review) return null
  if (review.source === 'none') {
    return (
      <div className="jd-review-summary">
        <p className="jd-review-line">
          <span className="jd-review-title">JD review:</span>{' '}
          <span className="jd-review-muted">no job description on file yet, so nothing has been reviewed.</span>
        </p>
      </div>
    )
  }
  const verdict = review.verdict || ''
  if (review.source === 'rules') {
    return (
      <div className="jd-review-summary">
        <p className="jd-review-line">
          <span className="jd-review-title">JD review:</span>{' '}
          <span className={`jd-review-verdict ${verdict}`}>{verdictLabel(verdict)}</span> · {pct(review.matchPct)}{' '}
          rule-based match <span className="jd-review-muted">· full review not run yet</span>
        </p>
      </div>
    )
  }
  const concerns = review.concerns || []
  const gaps = review.gaps || []
  return (
    <div className="jd-review-summary">
      <p className="jd-review-line">
        <span className="jd-review-title">JD review:</span>{' '}
        <span className={`jd-review-verdict ${verdict}`}>{verdictLabel(verdict)}</span> · {pct(review.matchPct)} match{' '}
        <span className="jd-review-muted">· rule-based {pct(review.ruleMatchPct)}</span>
      </p>
      {review.summary && <p className="jd-review-text">{review.summary}</p>}
      {concerns.length > 0 && (
        <p className="jd-review-text">
          <span className="jd-review-label">Concerns:</span>{' '}
          {concerns.map((c, i) => (
            <span key={c.check}>
              {i > 0 && '; '}
              <span className={c.status === 'fail' ? 'jd-review-fail' : undefined}>
                {c.status === 'fail' ? 'Dealbreaker: ' : ''}
                {c.check}
              </span>
            </span>
          ))}
        </p>
      )}
      <p className="jd-review-text">
        <span className="jd-review-label">Gaps:</span>{' '}
        {gaps.length ? gaps.join('; ') : 'none listed'}
        {review.moreGaps ? ` (+${review.moreGaps} more)` : ''}
      </p>
    </div>
  )
}
