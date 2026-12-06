import { describe, expect, it } from 'vitest'
import { filterThreads, formatMessageTime, isSkippedThread, leadsWithoutThread, type ThreadSummary } from './conversations'
import type { GlobalSearchResult } from '../priorityQueue'

function thread(over: Partial<ThreadSummary>): ThreadSummary {
  return {
    normalizedKey: 'acme::data engineer',
    company: 'Acme',
    title: 'Data Engineer',
    status: 'new',
    contactName: 'Pat Example',
    channel: 'linkedin',
    newestAt: '2026-11-03T10:00:00+00:00',
    newestDirection: 'inbound',
    unanswered: false,
    messageCount: 1,
    textMissingCount: 0,
    hasConversation: true,
    ...over,
  }
}

const THREADS = [
  thread({ normalizedKey: 'globex::ml engineer', company: 'Globex', title: 'ML Engineer', contactName: 'Sam Example', channel: 'email', unanswered: true }),
  thread({}),
  thread({ normalizedKey: 'initech::staff engineer', company: 'Initech', title: 'Staff Engineer', contactName: 'Lee Example', status: 'skipped' }),
]

describe('filterThreads', () => {
  it('keeps the backend order and returns everything for an empty filter', () => {
    expect(filterThreads(THREADS, '').map((t) => t.company)).toEqual(['Globex', 'Acme', 'Initech'])
  })

  it('matches every word against company, role, contact, status and channel', () => {
    expect(filterThreads(THREADS, 'sam').map((t) => t.company)).toEqual(['Globex'])
    expect(filterThreads(THREADS, 'engineer linkedin').map((t) => t.company)).toEqual(['Acme', 'Initech'])
    expect(filterThreads(THREADS, 'skipped').map((t) => t.company)).toEqual(['Initech'])
    expect(filterThreads(THREADS, 'nobody')).toEqual([])
  })

  it('can show only the unanswered threads', () => {
    expect(filterThreads(THREADS, '', true).map((t) => t.company)).toEqual(['Globex'])
    expect(filterThreads(THREADS, 'acme', true)).toEqual([])
  })
})

describe('leadsWithoutThread', () => {
  const index: GlobalSearchResult[] = [
    { normalizedKey: 'acme::data engineer', company: 'Acme', title: 'Data Engineer', tab: 'clarify' },
    { normalizedKey: 'acme::platform engineer', company: 'Acme', title: 'Platform Engineer', status: 'applied', tab: 'archived' },
    { normalizedKey: 'acme::old role', company: 'Acme', title: 'Old Role', status: 'deleted', tab: 'archived' },
    { normalizedKey: 'hooli::sre', company: 'Hooli', title: 'SRE', recruiterName: 'Kim Example', tab: 'archived' },
  ]

  it('offers matching leads that have no thread, and never a deleted one', () => {
    expect(leadsWithoutThread(index, THREADS, 'acme').map((l) => l.title)).toEqual(['Platform Engineer'])
    expect(leadsWithoutThread(index, THREADS, 'kim').map((l) => l.company)).toEqual(['Hooli'])
  })

  it('stays empty until two characters are typed, and stops at the limit', () => {
    expect(leadsWithoutThread(index, THREADS, '')).toEqual([])
    expect(leadsWithoutThread(index, THREADS, 'a')).toEqual([])
    expect(leadsWithoutThread(index, [], 'acme', 1)).toHaveLength(1)
  })
})

describe('thread helpers', () => {
  it('marks only skipped leads as skipped', () => {
    expect(isSkippedThread({ status: 'skipped' })).toBe(true)
    expect(isSkippedThread({ status: 'applied' })).toBe(false)
  })

  it('formats a time and leaves other text alone', () => {
    expect(formatMessageTime('')).toBe('')
    expect(formatMessageTime('yesterday')).toBe('yesterday')
    expect(formatMessageTime('2026-11-03T10:00:00+00:00')).toMatch(/2026/)
  })
})
