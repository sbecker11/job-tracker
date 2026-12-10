/** Made-up leads for the page's tests. No real people, companies or messages. */
import type { ReplyPlan } from '../lib/links'
import type {
  ArchivedLead,
  ClarifyItem,
  DecideLead,
  SendResumeItem,
  WaitItem,
  WorkflowPayload,
} from '../types'

export const THREAD_URL = 'https://www.linkedin.com/messaging/thread/2-testTHREAD01/'

export function clarifyItem(over: Partial<ClarifyItem> = {}): ClarifyItem {
  return {
    kind: 'lead',
    stage: 'clarify',
    channel: 'linkedin',
    company: 'Acme',
    title: 'Data Engineer',
    normalizedKey: 'acme::data engineer',
    recruiterName: 'Pat Example',
    ageDays: 2,
    contactAttempts: 1,
    ...over,
  }
}

export function sendResumeItem(over: Partial<SendResumeItem> = {}): SendResumeItem {
  return {
    kind: 'lead',
    stage: 'send_resume',
    channel: 'email',
    company: 'Globex',
    title: 'ML Engineer',
    normalizedKey: 'globex::ml engineer',
    recruiterName: 'Sam Example',
    recruiterEmail: 'sam@globex.example',
    ageDays: 4,
    contactAttempts: 1,
    ...over,
  }
}

export function waitItem(over: Partial<WaitItem> = {}): WaitItem {
  return {
    kind: 'lead',
    stage: 'wait_schedule',
    channel: 'email',
    company: 'Initech',
    title: 'Platform Engineer',
    normalizedKey: 'initech::platform engineer',
    recruiterName: 'Lee Example',
    ageDays: 9,
    waitingDays: 6,
    contactAttempts: 2,
    ...over,
  }
}

export function decideLead(over: Partial<DecideLead> = {}): DecideLead {
  return {
    company: 'Hooli',
    title: 'Staff Engineer',
    normalizedKey: 'hooli::staff engineer',
    ageDays: 1,
    ...over,
  }
}

export function archivedLead(over: Partial<ArchivedLead> = {}): ArchivedLead {
  return {
    normalizedKey: 'umbrella::analyst',
    company: 'Umbrella',
    title: 'Analyst',
    status: 'skipped',
    ageDays: 30,
    commCount: 2,
    ...over,
  }
}

export function payload(over: {
  clarify?: ClarifyItem[]
  sendResume?: SendResumeItem[]
  waitSchedule?: WaitItem[]
  decideApply?: Partial<WorkflowPayload['stages']['decideApply']>
  archivedLeads?: ArchivedLead[]
  rest?: Partial<WorkflowPayload>
} = {}): WorkflowPayload {
  return {
    generatedAt: '2026-11-05T10:00:00+00:00',
    pipeline: [],
    stages: {
      clarify: over.clarify ?? [],
      sendResume: over.sendResume ?? [],
      waitSchedule: over.waitSchedule ?? [],
      decideApply: {
        readyToApply: [],
        needsDecision: [],
        needsDecisionForced: [],
        awaitingLlmReview: [],
        jdUnresolved: [],
        ...over.decideApply,
      },
    },
    totalLeads: 0,
    notPrioritizedCount: 0,
    archivedLeads: over.archivedLeads,
    ...over.rest,
  }
}

export function replyPlan(over: Partial<ReplyPlan> = {}): ReplyPlan {
  return {
    channel: 'email',
    recipient: { name: 'Sam Example', email: 'sam@globex.example', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
    subject: 'RE: Globex ML Engineer',
    hasRecruiter: true,
    recruiterOwned: true,
    routes: [{ kind: 'compose', channel: 'email', to: 'sam@globex.example' }],
    ...over,
  }
}
