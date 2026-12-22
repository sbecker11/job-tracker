/** Conversations view data (REQUIREMENTS CONV-1): threads come from the local
 * API, which reads `pipeline/conversations.conversation_threads`. The page
 * only filters and displays them; it never works out who is unanswered, which
 * channel a thread is on, or how to reply. */

import type { ReplyPlan } from './links'
import type { JdReview } from '../types'
import { matchesSearch, type GlobalSearchResult } from '../priorityQueue'

export interface ThreadSummary {
  normalizedKey: string
  company: string
  title: string
  status: string
  contactName: string
  channel: string
  /** Newest message either side sent (automated mail and notes do not count). */
  newestAt: string
  newestDirection: '' | 'inbound' | 'outbound'
  /** A personal recruiter message has no reply yet (LIFE-8). */
  unanswered: boolean
  messageCount: number
  /** Inferred LinkedIn replies whose text was never recorded (TURN-6). */
  textMissingCount: number
  /** False for a lead opened to write the first message. */
  hasConversation: boolean
}

export interface ThreadMessage {
  id: number
  at: string
  direction: 'inbound' | 'outbound' | 'note'
  channel: string
  from: string
  summary: string
  body: string
  /** Job-alert or no-reply mail: kept in the thread, not the recruiter speaking. */
  automated: boolean
  textMissing: boolean
}

export interface ThreadDetail extends ThreadSummary {
  messages: ThreadMessage[]
}

export interface ThreadCompose {
  replyPlan?: ReplyPlan
  /** Greeting and sign-off to start from. */
  draft?: string
  /** The recruiter's newest message, for the quality check. */
  theirMessage?: string
  /** Short JD-review summary shown above Take action (CARD-22). */
  jdReview?: JdReview | null
}

export interface OpenThread {
  thread: ThreadDetail
  compose: ThreadCompose
}

async function getJson<T>(url: string): Promise<T> {
  let res: Response
  let body: { ok?: boolean; error?: string }
  try {
    res = await fetch(url, { cache: 'no-store' })
    body = (await res.json()) as { ok?: boolean; error?: string }
  } catch {
    throw new Error('Could not reach the local API on mini1 for conversations.')
  }
  if (!res.ok || body.ok === false) throw new Error(body.error || `Conversations request failed (${res.status}).`)
  return body as T
}

export async function fetchThreads(): Promise<ThreadSummary[]> {
  return (await getJson<{ threads: ThreadSummary[] }>('/api/conversations')).threads
}

export async function fetchThread(normalizedKey: string): Promise<OpenThread> {
  return getJson<OpenThread>(`/api/conversations?key=${encodeURIComponent(normalizedKey)}`)
}

export function isSkippedThread(thread: Pick<ThreadSummary, 'status'>): boolean {
  return thread.status === 'skipped'
}

/** The list's text filter: every word must appear in the company, role, contact,
 * status or channel. The order (newest first) is the backend's and is kept. */
export function filterThreads(
  threads: ThreadSummary[],
  query: string,
  unansweredOnly = false,
): ThreadSummary[] {
  return threads.filter(
    (t) =>
      (!unansweredOnly || t.unanswered) &&
      matchesSearch([t.company, t.title, t.contactName, t.status, t.channel], query),
  )
}

/** Leads that match the filter but have no conversation yet, so Shawn can
 * write first. Empty until something is typed. */
export function leadsWithoutThread(
  index: GlobalSearchResult[],
  threads: ThreadSummary[],
  query: string,
  limit = 8,
): GlobalSearchResult[] {
  if (query.trim().length < 2) return []
  const have = new Set(threads.map((t) => t.normalizedKey))
  const out: GlobalSearchResult[] = []
  for (const lead of index) {
    if (have.has(lead.normalizedKey) || lead.status === 'deleted') continue
    if (!matchesSearch([lead.company, lead.title, lead.recruiterName, lead.recruiterEmail, lead.recruiterPhone], query)) {
      continue
    }
    out.push(lead)
    if (out.length >= limit) break
  }
  return out
}

/** "Nov 3, 2:15 PM" in the reader's time zone; the raw text when it is not a date. */
export function formatMessageTime(at: string): string {
  if (!at) return ''
  const d = new Date(at)
  return Number.isNaN(d.getTime())
    ? at
    : d.toLocaleString([], { year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}
