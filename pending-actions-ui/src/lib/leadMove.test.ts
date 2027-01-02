import { describe, expect, it } from 'vitest'
import { describeMove, followFrom, rowNumber } from './leadMove'

const rows = [
  { id: 'a', normalizedKey: 'acme::de', company: 'Acme', title: 'Data Engineer' },
  { id: 'u1' },
  { id: 'b', normalizedKey: 'globex::ml', company: 'Globex' },
]

describe('leadMove', () => {
  it('numbers rows the way the list shows them', () => {
    expect(rowNumber(rows, 'acme::de')).toBe(1)
    expect(rowNumber(rows, 'b')).toBe(3)
    expect(rowNumber(rows, 'missing')).toBe(0)
  })

  it('remembers the lead and its number, by row id or lead key', () => {
    expect(followFrom(rows, 'a')).toEqual({ key: 'acme::de', from: 1, name: 'Acme — Data Engineer' })
    expect(followFrom(rows, 'globex::ml')).toEqual({ key: 'globex::ml', from: 3, name: 'Globex' })
    expect(followFrom(rows, 'u1')).toBeNull() // an unmatched pitch has no lead to follow
    expect(followFrom(rows, 'nope')).toBeNull()
    expect(followFrom([{ id: 'x', normalizedKey: 'k' }], 'x')?.name).toBe('This lead')
  })

  it('says how the lead moved', () => {
    const base = { name: 'Acme — Data Engineer', from: 5 }
    expect(describeMove({ ...base, to: 14, section: 'Waiting on recruiter', status: 'New' })).toBe(
      'Acme — Data Engineer: now in Waiting on recruiter, status New · moved down from #5 to #14',
    )
    expect(describeMove({ ...base, to: 2 })).toBe('Acme — Data Engineer: moved up from #5 to #2')
    expect(describeMove({ ...base, to: 5, status: 'Applied' })).toBe('Acme — Data Engineer: status Applied · still #5')
    expect(describeMove({ ...base, to: 0 })).toBe('Acme — Data Engineer: no longer in this list')
    expect(describeMove({ ...base, to: 0, otherList: 'Closed' })).toBe('Acme — Data Engineer: moved to Closed')
    expect(describeMove({ ...base, to: 3, otherList: 'Closed' })).toBe('Acme — Data Engineer: moved to Closed, #3')
  })
})
