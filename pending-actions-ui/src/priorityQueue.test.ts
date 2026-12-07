import { describe, expect, it } from 'vitest'
import { leadAnchorId } from './lib/links'
import { matchesLeadQuery, normalizeQuery } from './leadSearch'
import {
  buildContactPriorityQueue,
  buildGlobalSearchIndex,
  contactQueueCounts,
  decideApplyCount,
  filterContactQueue,
  filterPriorityQueue,
  findKeyForAnchorId,
  allLeadKeys,
  isActiveWork,
  locateLeadFilters,
  locateLeadTab,
  matchesSearch,
  replyAckKey,
  searchGlobalIndex,
  sectionOptions,
  sortPriorityQueue,
  statusCounts,
  type ContactPriorityItem,
} from './priorityQueue'
import { STAGE_ORDER } from './types'
import {
  THREAD_URL,
  archivedLead,
  clarifyItem,
  decideLead,
  payload,
  replyPlan,
  sendResumeItem,
  waitItem,
} from './testing/fixtures'

function row(over: Partial<ContactPriorityItem>): ContactPriorityItem {
  return {
    id: 'row',
    stage: 'clarify',
    company: 'Acme',
    title: 'Data Engineer',
    recruiterName: '',
    ageDays: 0,
    contactAttempts: 1,
    kind: 'lead',
    ...over,
  }
}

const FULL = payload({
  clarify: [clarifyItem({ replyId: 'reply-1', todayTier: 1, todayLabel: 'Answer today', todayRank: 1, status: 'new' })],
  sendResume: [sendResumeItem({ todayTier: 2, todayLabel: 'Send résumé', todayRank: 2, status: 'package_generated' })],
  waitSchedule: [waitItem({ todayTier: 3, todayLabel: 'Waiting', todayRank: 3, status: 'applied' })],
  decideApply: {
    readyToApply: [decideLead({ todayRank: 4, verdict: 'pursue' })],
    needsDecision: [decideLead({ normalizedKey: 'hooli::sre', title: 'SRE', todayRank: 5, status: 'new' })],
    needsDecisionForced: [decideLead({ normalizedKey: 'hooli::forced', title: 'Forced', todayRank: 6 })],
    awaitingLlmReview: [decideLead({ normalizedKey: 'hooli::review', title: 'Review', todayRank: 7 })],
    jdUnresolved: [decideLead({ normalizedKey: 'hooli::no jd', title: 'No JD', todayRank: 8 })],
  },
  archivedLeads: [
    archivedLead({ decidedAt: '2026-10-01T09:00:00+00:00' }),
    archivedLead({
      normalizedKey: 'acme inc::data engineer',
      company: 'Acme Inc',
      title: 'Data Engineer',
      duplicateOfKey: 'acme::data engineer',
      duplicateOfCompany: 'Acme',
      duplicateOfTitle: 'Data Engineer',
      decidedAt: '2026-10-03T09:00:00+00:00',
    }),
  ],
})

describe('STAGE_ORDER', () => {
  it('lists the four stages in funnel order', () => {
    expect(STAGE_ORDER).toEqual(['clarify', 'send_resume', 'wait_schedule', 'decide_apply'])
  })
})

describe('buildContactPriorityQueue', () => {
  it('puts every lead on one list in todayRank order, closed leads last', () => {
    const queue = buildContactPriorityQueue(FULL)
    expect(queue.map((i) => i.id)).toEqual([
      'reply-1',
      'send:globex::ml engineer',
      'wait:initech::platform engineer',
      'decide:readyToApply:hooli::staff engineer',
      'decide:needsDecision:hooli::sre',
      'decide:needsDecisionForced:hooli::forced',
      'decide:awaitingLlmReview:hooli::review',
      'decide:jdUnresolved:hooli::no jd',
      // Unranked rows: the newer decision first.
      'archived:acme inc::data engineer',
      'archived:umbrella::analyst',
    ])
    expect(queue.map((i) => i.stage).slice(-2)).toEqual(['duplicates_skipped', 'archived'])
  })

  it('carries the card fields each stage needs', () => {
    const plan = replyPlan()
    const queue = buildContactPriorityQueue(
      payload({
        clarify: [
          clarifyItem({
            title: '',
            subject: 'Contract role',
            contactAttempts: 0,
            actionHint: 'Answer their question',
            draftReply: 'Hi Pat,',
            messageBody: 'Are you open to a contract role?',
            replyPlan: plan,
            declineGreeting: 'Hi Pat,\n\nThank you.',
            postDecline: true,
            lowMatch: true,
          }),
        ],
        waitSchedule: [waitItem({ followUpDue: true, followUpThresholdDays: 5, staleActive: true, reopened: true })],
        decideApply: { readyToApply: [decideLead({ applyUrl: 'https://jobs.example/1', matchPct: 82 })] },
      }),
    )
    const clarify = queue.find((i) => i.stage === 'clarify')!
    expect(clarify).toMatchObject({
      title: 'Contract role',
      contactAttempts: 1,
      nextAction: 'Answer their question',
      draftReply: 'Hi Pat,',
      messageBody: 'Are you open to a contract role?',
      replyPlan: plan,
      declineGreeting: 'Hi Pat,\n\nThank you.',
      postDecline: true,
      lowMatch: true,
    })
    expect(queue.find((i) => i.stage === 'wait_schedule')).toMatchObject({
      waitingDays: 6,
      followUpDue: true,
      followUpThresholdDays: 5,
      staleActive: true,
      reopened: true,
    })
    expect(queue.find((i) => i.stage === 'decide_apply')).toMatchObject({
      decideBucket: 'readyToApply',
      kind: 'readyToApply',
      applyUrl: 'https://jobs.example/1',
      matchPct: 82,
      contactAttempts: 0,
    })
  })

  it('describes a closed lead and a duplicate in words', () => {
    const queue = buildContactPriorityQueue(
      payload({
        archivedLeads: [
          archivedLead({}),
          archivedLead({ normalizedKey: 'k2', status: 'rejected' }),
          archivedLead({ normalizedKey: 'k3', status: '', duplicateOfKey: 'k1' }),
          archivedLead({ normalizedKey: 'k4', duplicateOfKey: 'k1', duplicateOfTitle: 'Analyst', duplicateOfCompany: 'Umbrella' }),
        ],
      }),
    )
    const byKey = Object.fromEntries(queue.map((i) => [i.normalizedKey, i]))
    expect(byKey['umbrella::analyst'].actionHint).toBe('Status: Closed - skipped')
    expect(byKey['umbrella::analyst'].nextAction).toMatch(/^Closed — browse history/)
    expect(byKey.k2.actionHint).toBe('Status: rejected')
    expect(byKey.k3.actionHint).toBeUndefined()
    expect(byKey.k3.nextAction).toBe('Duplicate of another lead.')
    expect(byKey.k4.nextAction).toBe('Duplicate of Analyst @ Umbrella.')
    expect(byKey.k4.kind).toBe('duplicate')
  })

  it('shows a lead once, in its earliest stage', () => {
    const queue = buildContactPriorityQueue(
      payload({
        clarify: [clarifyItem({})],
        waitSchedule: [waitItem({ normalizedKey: 'acme::data engineer' })],
        archivedLeads: [archivedLead({ normalizedKey: 'acme::data engineer' })],
      }),
    )
    expect(queue).toHaveLength(1)
    expect(queue[0].stage).toBe('clarify')

    const laterFirst = buildContactPriorityQueue(
      payload({
        sendResume: [sendResumeItem({ normalizedKey: 'same' })],
        clarify: [clarifyItem({ normalizedKey: 'same' })],
      }),
    )
    expect(laterFirst.map((i) => i.stage)).toEqual(['clarify'])
  })

  it('collapses the two copies of an unmatched message, keeping the LinkedIn one', () => {
    const unmatched = (over: Partial<Parameters<typeof clarifyItem>[0]>) =>
      clarifyItem({ kind: 'unmatched', normalizedKey: undefined, company: '', title: '', ...over })
    const queue = buildContactPriorityQueue(
      payload({
        clarify: [
          unmatched({ messageId: 'imap:101', threadUrl: THREAD_URL, recruiterName: 'Pat Example' }),
          unmatched({ messageId: 'gmail-55', threadUrl: THREAD_URL, recruiterName: 'Pat Example' }),
          unmatched({ messageId: 'gmail-77', threadUrl: 'https://www.linkedin.com/messaging/thread/2-other/' }),
          unmatched({ messageId: 'imap:303', threadUrl: 'https://www.linkedin.com/messaging/thread/2-other/' }),
          unmatched({ messageId: 'gmail-88', threadUrl: 'https://www.linkedin.com/messaging/thread/2-third/' }),
          unmatched({ messageId: 'gmail-89', threadUrl: 'https://www.linkedin.com/messaging/thread/2-third/' }),
          unmatched({ messageId: undefined, subject: 'Quick question', recruiterName: 'Kim Example' }),
        ],
      }),
    )
    expect(queue.map((i) => i.id).sort()).toEqual(['clarify:Quick question:Kim Example', 'gmail-55', 'gmail-77', 'gmail-88'])
  })

  it('breaks rank ties by urgency, attempts, recency, stage and name', () => {
    const order = (data: Parameters<typeof payload>[0]) => buildContactPriorityQueue(payload(data)).map((i) => i.normalizedKey)

    // A reply that is due beats a follow-up that is due, which beats plain contact work.
    expect(
      order({
        sendResume: [sendResumeItem({ normalizedKey: 'plain' })],
        waitSchedule: [waitItem({ normalizedKey: 'followup', followUpDue: true })],
        clarify: [clarifyItem({ normalizedKey: 'due', replyDue: true })],
      }),
    ).toEqual(['due', 'followup', 'plain'])

    // In Decide/apply, a lead whose recruiter asked for a résumé comes first.
    expect(
      order({
        decideApply: {
          needsDecision: [decideLead({ normalizedKey: 'quiet' })],
          readyToApply: [decideLead({ normalizedKey: 'asked', resumeRequested: true })],
        },
      }),
    ).toEqual(['asked', 'quiet'])

    // More attempts first, then the longest unanswered, then the longest waiting.
    expect(
      order({
        clarify: [
          clarifyItem({ normalizedKey: 'one', contactAttempts: 1, unansweredDays: 9 }),
          clarifyItem({ normalizedKey: 'three', contactAttempts: 3 }),
          clarifyItem({ normalizedKey: 'one-older', contactAttempts: 1, unansweredDays: 12 }),
        ],
      }),
    ).toEqual(['three', 'one-older', 'one'])
    expect(
      order({
        waitSchedule: [
          waitItem({ normalizedKey: 'short', waitingDays: 2 }),
          waitItem({ normalizedKey: 'long', waitingDays: 20 }),
        ],
      }),
    ).toEqual(['long', 'short'])

    // Same everything: earlier stage, then company name; a blank company uses the recruiter.
    expect(
      order({
        sendResume: [sendResumeItem({ normalizedKey: 'send', ageDays: 3, contactAttempts: 1 })],
        clarify: [
          clarifyItem({ normalizedKey: 'zeta', company: 'Zeta', ageDays: 3 }),
          clarifyItem({ normalizedKey: 'by-recruiter', company: '', recruiterName: 'Avery Example', ageDays: 3 }),
        ],
      }),
    ).toEqual(['by-recruiter', 'zeta', 'send'])

    // A closed lead with no usable decision date sorts after one that has it.
    expect(
      order({
        archivedLeads: [
          archivedLead({ normalizedKey: 'undated', company: 'Bravo' }),
          archivedLead({ normalizedKey: 'bad-date', company: 'Alpha', decidedAt: 'not a date' }),
          archivedLead({ normalizedKey: 'dated', company: 'Zulu', decidedAt: '2026-10-01T00:00:00Z' }),
        ],
      }),
    ).toEqual(['dated', 'bad-date', 'undated'])
  })
})

describe('sectionOptions', () => {
  it('lists each section once, in page order', () => {
    const items = [
      row({ todayTier: 3, todayLabel: 'Waiting' }),
      row({ todayTier: 1, todayLabel: 'Answer today' }),
      row({ todayTier: 1, todayLabel: 'Answer today (again)' }),
      row({ todayTier: 2 }),
      row({}),
    ]
    expect(sectionOptions(items)).toEqual([
      { id: 'tier-1', label: 'Answer today' },
      { id: 'tier-3', label: 'Waiting' },
    ])
  })
})

describe('locating a lead', () => {
  it('finds the chip that shows a lead', () => {
    expect(locateLeadTab(FULL, 'acme::data engineer')).toBe('all')
    expect(locateLeadTab(FULL, 'hooli::no jd')).toBe('all')
    expect(locateLeadTab(FULL, 'umbrella::analyst')).toBe('archived')
    expect(locateLeadTab(FULL, 'acme inc::data engineer')).toBe('duplicates_skipped')
    expect(locateLeadTab(FULL, 'nobody::nothing')).toBeNull()
    expect(locateLeadTab(payload(), 'umbrella::analyst')).toBeNull()
  })

  it('gives the stage and status filters that keep a lead visible', () => {
    expect(locateLeadFilters(FULL, 'globex::ml engineer')).toEqual({ stage: 'all', status: 'active' })
    expect(locateLeadFilters(FULL, 'umbrella::analyst')).toEqual({ stage: 'archived', status: 'skipped' })
    expect(locateLeadFilters(FULL, 'acme inc::data engineer')).toEqual({ stage: 'duplicates_skipped', status: 'skipped' })
    expect(locateLeadFilters(payload({ archivedLeads: [archivedLead({ status: '' })] }), 'umbrella::analyst')).toEqual({
      stage: 'archived',
      status: 'any',
    })
    expect(locateLeadFilters(FULL, 'nobody::nothing')).toBeNull()
  })

  it('maps a row anchor id back to its lead key', () => {
    expect(allLeadKeys(FULL).size).toBe(10)
    expect(allLeadKeys(payload({ clarify: [clarifyItem({ normalizedKey: undefined })] })).size).toBe(0)
    expect(findKeyForAnchorId(FULL, leadAnchorId('hooli::sre'))).toBe('hooli::sre')
    expect(findKeyForAnchorId(FULL, 'lead-missing')).toBeNull()
  })

  it('counts the Decide/apply buckets', () => {
    expect(decideApplyCount(FULL.stages.decideApply)).toBe(5)
  })
})

describe('filterPriorityQueue', () => {
  const queue = buildContactPriorityQueue(FULL)
  const keys = (items: ContactPriorityItem[]) => items.map((i) => i.normalizedKey)

  it('shows active work by default and one stage when a chip is picked', () => {
    expect(filterPriorityQueue(queue, 'all', 'active')).toHaveLength(8)
    expect(keys(filterPriorityQueue(queue, 'wait_schedule', 'active'))).toEqual(['initech::platform engineer'])
    expect(keys(filterPriorityQueue(queue, 'tier-2', 'any'))).toEqual(['globex::ml engineer'])
  })

  it('shows closed leads only when asked', () => {
    expect(keys(filterPriorityQueue(queue, 'archived', 'any'))).toEqual(['acme inc::data engineer', 'umbrella::analyst'])
    expect(keys(filterPriorityQueue(queue, 'duplicates_skipped', 'any'))).toEqual(['acme inc::data engineer'])
    expect(filterPriorityQueue(queue, 'archived', 'active')).toEqual([])
    expect(filterPriorityQueue(queue, 'all', 'any')).toHaveLength(10)
    expect(filterPriorityQueue(queue, 'all', '')).toHaveLength(10)
  })

  it('filters by lead status', () => {
    expect(keys(filterPriorityQueue(queue, 'all', 'applied'))).toEqual(['initech::platform engineer'])
    expect(keys(filterPriorityQueue(queue, 'all', 'skipped'))).toEqual(['acme inc::data engineer', 'umbrella::analyst'])
  })

  it('shows only the duplicates of one lead, whatever the other filters say', () => {
    expect(keys(filterPriorityQueue(queue, 'clarify', 'active', 'acme::data engineer'))).toEqual(['acme inc::data engineer'])
  })

  it('keeps the older single-argument filter working', () => {
    expect(keys(filterContactQueue(queue, 'clarify'))).toEqual(['acme::data engineer'])
    expect(filterContactQueue(queue, 'archived')).toHaveLength(2)
    expect(filterContactQueue(queue, 'duplicates_skipped')).toHaveLength(1)
  })
})

describe('sortPriorityQueue', () => {
  const items = [
    row({ id: 'b', company: 'beta', ageDays: 5 }),
    row({ id: 'a', company: 'Alpha', ageDays: 5 }),
    row({ id: 'n', company: '', recruiterName: 'Avery', ageDays: 1 }),
    row({ id: 'o', company: 'Old', ageDays: 40 }),
  ]

  it('leaves the ranked order alone for priority', () => {
    expect(sortPriorityQueue(items, 'priority')).toBe(items)
  })

  it('sorts by age either way, then by name, without changing the input', () => {
    expect(sortPriorityQueue(items, 'age_desc').map((i) => i.id)).toEqual(['o', 'a', 'b', 'n'])
    expect(sortPriorityQueue(items, 'age_asc').map((i) => i.id)).toEqual(['n', 'a', 'b', 'o'])
    expect(items.map((i) => i.id)).toEqual(['b', 'a', 'n', 'o'])
  })
})

describe('counts', () => {
  const queue = buildContactPriorityQueue(FULL)

  it('counts rows per chip; duplicates also count as archived', () => {
    expect(contactQueueCounts(queue)).toEqual({
      all: 8,
      clarify: 1,
      send_resume: 1,
      wait_schedule: 1,
      decide_apply: 5,
      duplicates_skipped: 1,
      archived: 2,
    })
  })

  it('counts rows per lead status, skipping rows without one', () => {
    expect(statusCounts(queue)).toEqual({ new: 2, package_generated: 1, applied: 1, skipped: 2 })
  })

  it('knows active work from closed', () => {
    expect(isActiveWork(row({ stage: 'decide_apply' }))).toBe(true)
    expect(isActiveWork(row({ stage: 'archived' }))).toBe(false)
  })
})

describe('replyAckKey', () => {
  it('prefers the message id, then the reply id, then the row id', () => {
    expect(replyAckKey(row({ messageId: 'm1', replyId: 'r1' }))).toBe('m1')
    expect(replyAckKey(row({ replyId: 'r1' }))).toBe('r1')
    expect(replyAckKey(row({ id: 'row-9' }))).toBe('row-9')
  })
})

describe('global search', () => {
  it('indexes each lead once with the chip it lives on', () => {
    const index = buildGlobalSearchIndex(
      payload({
        ...{
          clarify: [
            clarifyItem({ title: '', subject: 'Contract role' }),
            clarifyItem({ kind: 'unmatched', normalizedKey: undefined }),
          ],
          sendResume: [sendResumeItem({}), sendResumeItem({ normalizedKey: 'acme::data engineer' })],
          waitSchedule: [waitItem({})],
          decideApply: { readyToApply: [decideLead({ verdict: 'pursue' })] },
          archivedLeads: [archivedLead({}), archivedLead({ normalizedKey: 'dup', duplicateOfKey: 'umbrella::analyst' })],
        },
      }),
    )
    expect(index.map((r) => [r.normalizedKey, r.tab])).toEqual([
      ['acme::data engineer', 'clarify'],
      ['globex::ml engineer', 'send_resume'],
      ['initech::platform engineer', 'wait_schedule'],
      ['hooli::staff engineer', 'decide_apply'],
      ['umbrella::analyst', 'archived'],
      ['dup', 'duplicates_skipped'],
    ])
    expect(index[0].title).toBe('Contract role')
    expect(index[3].status).toBe('pursue')
  })

  it('needs every word to match some field, and matches phone digits', () => {
    const fields = ['Globex', 'ML Engineer', 'Sam Example', undefined, '(555) 010-0199']
    expect(matchesSearch(fields, '')).toBe(true)
    expect(matchesSearch(fields, 'globex engineer')).toBe(true)
    expect(matchesSearch(fields, 'globex analyst')).toBe(false)
    expect(matchesSearch(fields, '5550100')).toBe(true)
    expect(matchesSearch(fields, '50')).toBe(false)
    // Words do not match across two fields.
    expect(matchesSearch(['ab', 'cd'], 'bc')).toBe(false)
  })

  it('returns matches up to the limit and nothing for a blank query', () => {
    const index = buildGlobalSearchIndex(FULL)
    expect(searchGlobalIndex(index, '  ')).toEqual([])
    expect(searchGlobalIndex(index, 'hooli').map((r) => r.title)).toEqual(['Staff Engineer', 'SRE', 'Forced', 'Review', 'No JD'])
    expect(searchGlobalIndex(index, 'hooli', 2)).toHaveLength(2)
  })
})

describe('leadSearch', () => {
  it('trims and lower-cases the query', () => {
    expect(normalizeQuery('  GloBex ')).toBe('globex')
  })

  it('matches on any lead field, including the lead it duplicates', () => {
    const lead = {
      company: 'Globex',
      title: 'ML Engineer',
      recruiterName: 'Sam Example',
      recruiterEmail: 'sam@globex.example',
      recruiterPhone: '555-0100',
      duplicateOfCompany: 'Globex Corp',
      duplicateOfTitle: 'Machine Learning Engineer',
    }
    expect(matchesLeadQuery(lead, '')).toBe(true)
    for (const q of ['globex', 'ml eng', 'sam ex', 'sam@', '0100', 'corp', 'machine']) {
      expect(matchesLeadQuery(lead, q)).toBe(true)
    }
    expect(matchesLeadQuery(lead, 'initech')).toBe(false)
    expect(matchesLeadQuery({}, 'x')).toBe(false)
  })
})
