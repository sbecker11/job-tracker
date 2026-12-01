import { describe, expect, it } from 'vitest'
import { leadAnchorHref, leadAnchorId } from './links'

/** Mirrors `job_tracker.pipeline.find_mail.lead_href` anchor collapsing so a
 * Find JD "View card" href always targets the same DOM id the queue rows use. */
function pythonStyleAnchor(normalizedKey: string): string {
  return `lead-${normalizedKey.replace(/[^a-zA-Z0-9_-]/g, '-')}`
}

describe('leadAnchorId / leadAnchorHref', () => {
  it('collapses company::title the same way Find JD lead_href does', () => {
    const key = 'artech::data engineer'
    expect(leadAnchorId(key)).toBe('lead-artech--data-engineer')
    expect(leadAnchorId(key)).toBe(pythonStyleAnchor(key))
    expect(leadAnchorHref(key)).toBe('#lead-artech--data-engineer')
  })

  it('keeps already-safe characters and collapses the rest', () => {
    const key = 'company_TBD::senior swe (remote)'
    expect(leadAnchorId(key)).toBe(pythonStyleAnchor(key))
    expect(leadAnchorHref(key)).toBe(`#${leadAnchorId(key)}`)
  })
})
