import { describe, expect, it } from 'vitest'
import { findKeyForAnchorId, locateLeadFilters } from './priorityQueue'
import { leadAnchorId } from './lib/links'
import type { ArchivedLead, ClarifyItem, WorkflowPayload } from './types'

function emptyDecideApply(): WorkflowPayload['stages']['decideApply'] {
  return {
    readyToApply: [],
    needsDecision: [],
    needsDecisionForced: [],
    awaitingLlmReview: [],
    jdUnresolved: [],
  }
}

function basePayload(over: Partial<WorkflowPayload> = {}): WorkflowPayload {
  return {
    generatedAt: '2026-11-30T12:00:00Z',
    totalLeads: 0,
    notPrioritizedCount: 0,
    pipeline: [],
    stages: {
      clarify: [],
      sendResume: [],
      waitSchedule: [],
      decideApply: emptyDecideApply(),
    },
    archivedLeads: [],
    ...over,
  }
}

describe('locateLeadFilters (Find JD View card jump)', () => {
  it('routes an active clarify lead to All + Active work', () => {
    const key = 'acme::engineer'
    const clarify: ClarifyItem = {
      kind: 'qualify',
      stage: 'clarify',
      channel: 'email',
      company: 'Acme',
      title: 'Engineer',
      normalizedKey: key,
      ageDays: 1,
      contactAttempts: 0,
    }
    const data = basePayload({
      stages: {
        clarify: [clarify],
        sendResume: [],
        waitSchedule: [],
        decideApply: emptyDecideApply(),
      },
    })
    expect(locateLeadFilters(data, key)).toEqual({ stage: 'all', status: 'active' })
    expect(findKeyForAnchorId(data, leadAnchorId(key))).toBe(key)
  })

  it('routes a skipped archived lead to Archived with its status', () => {
    const key = 'artech::data engineer'
    const archived: ArchivedLead = {
      normalizedKey: key,
      company: 'Artech',
      title: 'Data Engineer',
      status: 'skipped',
      ageDays: 10,
      commCount: 1,
    }
    const data = basePayload({ archivedLeads: [archived] })
    expect(locateLeadFilters(data, key)).toEqual({ stage: 'archived', status: 'skipped' })
    expect(findKeyForAnchorId(data, leadAnchorId(key))).toBe(key)
  })

  it('returns null when the lead is not on the dashboard', () => {
    expect(locateLeadFilters(basePayload(), 'missing::role')).toBeNull()
  })
})
