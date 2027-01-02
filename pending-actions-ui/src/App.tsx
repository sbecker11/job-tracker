import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ContactFilterBar, statusFilterOptions } from './components/ContactFilterBar'
import { ContactPriorityQueue } from './components/ContactPriorityQueue'
import { ConversationsView } from './components/ConversationsView'
import { DeclineReasonsContext } from './lib/declineReasons'
import { FindLead } from './components/FindLead'
import { FindMailSearch } from './components/FindMailSearch'
import { LEAD_STATUS_OPTIONS } from './components/ManageLeadStatus'
import { describeMove, followFrom, rowNumber, type MoveRow } from './lib/leadMove'
import { ScheduleHealthBanner } from './components/ScheduleHealthBanner'
import { LocalOnlyBanner } from './components/LocalOnlyBanner'
import { scrollToLeadRow, serverLocalOnlyAddress } from './lib/links'
import {
  allLeadKeys,
  buildContactPriorityQueue,
  buildGlobalSearchIndex,
  contactQueueCounts,
  filterPriorityQueue,
  findKeyForAnchorId,
  locateLeadFilters,
  replyAckKey,
  sectionOptions,
  sortPriorityQueue,
  statusCounts,
  type ContactFilter,
  type ContactPriorityItem,
  type GlobalSearchResult,
  type LeadSort,
  type StatusFilter,
} from './priorityQueue'
import type { DeclineReason, WorkflowPayload } from './types'
import './App.css'

const DATA_URL = '/pending-actions.json'
/** Custom URL helper re-runs render_pending_actions.py (see tools/refresh-pending). */
const REGEN_HREF = 'refreshpending://run?no_open=1'
/** Custom URL helper runs comms_fast_cycle.py (see tools/reply-sent). */
const REPLY_SENT_HREF = 'replysent://run'
/** Custom URL helper runs triage_imap_now.py (see tools/triage-imap-now). */
const TRIAGE_IMAP_HREF = 'triageimap://run'
/** Max time to keep the spinner if the helper never finishes / isn't installed. */
const REGEN_TIMEOUT_MS = 120_000
/** Full mailbox tick is slower than render-only; allow ~3 minutes. */
const REPLY_SENT_TIMEOUT_MS = 180_000
/** Full JD-resolve + LLM-extract + LLM-score + generate for one message can
 * run longer than the lightweight Reply-sent scan; allow ~4 minutes. */
const TRIAGE_IMAP_TIMEOUT_MS = 240_000
const REGEN_POLL_MS = 1500
/** How often to silently re-fetch pending-actions.json in the background
 * (see the effect that uses this below). Faster than comms_fast_cycle.py's
 * own ~3-minute LaunchAgent cadence — this is just a cheap static-file GET,
 * not an LLM-billed step, so polling a bit ahead of "how often the backend
 * could realistically have new data" is fine and keeps a left-open tab
 * from ever drifting more than ~1 minute stale. */
const BACKGROUND_REFRESH_MS = 60_000
/** How long a RecordReply click waits for the regenerated page to show the reply logged. */
const RECORD_REPLY_TIMEOUT_MS = 600_000
/** Poll cadence while a RecordReply confirm is outstanding (the helper regenerates on success). */
const RECORD_REPLY_POLL_MS = 5_000
const NO_DECLINE_REASONS: DeclineReason[] = []
/** After a Decline/Apply/Reply-sent click, how long to wait for the one-card
 * update before falling back to a full Regenerate. */
const CARD_PATCH_WAIT_MS = 20_000
/** Inbound message ids whose Reply sent already completed (survives refresh). */
const REPLY_SENT_ACK_STORAGE_KEY = 'pending-actions.replySentAck'

function loadReplySentAcks(): Record<string, true> {
  try {
    const raw = localStorage.getItem(REPLY_SENT_ACK_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as Record<string, unknown>
    const out: Record<string, true> = {}
    for (const [k, v] of Object.entries(parsed)) {
      if (v) out[k] = true
    }
    return out
  } catch {
    return {}
  }
}

function saveReplySentAcks(acks: Record<string, true>) {
  try {
    localStorage.setItem(REPLY_SENT_ACK_STORAGE_KEY, JSON.stringify(acks))
  } catch {
    /* ignore quota / private mode */
  }
}

async function fetchWorkflow(): Promise<WorkflowPayload> {
  const res = await fetch(`${DATA_URL}?_=${Date.now()}`, { cache: 'no-store' })
  if (!res.ok) {
    throw new Error(
      `${res.status} loading ${DATA_URL}. Run: python scripts/render_pending_actions.py --no-rescore`,
    )
  }
  return res.json() as Promise<WorkflowPayload>
}

/** "last generated HH:MM:SS ago", ticking live off `nowMs`. */
function formatGeneratedAgo(generatedAt: string | undefined, nowMs: number): string {
  const then = generatedAt ? new Date(generatedAt).getTime() : NaN
  if (!generatedAt || Number.isNaN(then)) return 'last generated —'
  const totalSeconds = Math.max(0, Math.floor((nowMs - then) / 1000))
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  return `last generated ${pad(hours)}:${pad(minutes)}:${pad(seconds)} ago`
}

/** recruiting-automation's run_cycle.sh (which calls render_pending_actions.py)
 * is launchd-scheduled hourly (`StartInterval=3600` in install.sh) — this is
 * an estimate assuming that schedule stayed on since the last render, not a
 * guarantee (it no-ops during a HALT/expiry window). */
const AUTO_GENERATE_INTERVAL_MS = 3600_000

function formatNextAutoGenerate(generatedAt: string | undefined, nowMs: number): string {
  const then = generatedAt ? new Date(generatedAt).getTime() : NaN
  if (!generatedAt || Number.isNaN(then)) return 'next auto-generate —'
  const remainingMs = then + AUTO_GENERATE_INTERVAL_MS - nowMs
  if (remainingMs <= 0) return 'next auto-generate due now'
  const totalSeconds = Math.floor(remainingMs / 1000)
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  return `next auto-generate in ${pad(hours)}:${pad(minutes)}:${pad(seconds)}`
}

function fireCustomUrl(href: string) {
  // Prefer a hidden iframe so the Vite tab is not navigated away by the
  // custom URL scheme (window.location.href can unload the SPA).
  const iframe = document.createElement('iframe')
  iframe.style.display = 'none'
  iframe.src = href
  document.body.appendChild(iframe)
  window.setTimeout(() => iframe.remove(), 5_000)
}

/** The page's two views: the ranked task list, and every recruiter thread (CONV-2). */
type PageView = 'tasks' | 'conversations'

export default function App() {
  const [data, setData] = useState<WorkflowPayload | null>(null)
  const [view, setView] = useState<PageView>('tasks')
  const [error, setError] = useState('')
  const [filter, setFilter] = useState<ContactFilter>('all')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('active')
  const [leadSort, setLeadSort] = useState<LeadSort>('priority')
  const [regenerating, setRegenerating] = useState(false)
  const [replyScanningId, setReplyScanningId] = useState('')
  /** Ack key captured at click — locked only after scan finishes. */
  const [replyScanningAckKey, setReplyScanningAckKey] = useState('')
  /** Inbound ids already acknowledged after a successful Reply sent scan. */
  const [replySentDone, setReplySentDone] = useState<Record<string, true>>(loadReplySentAcks)
  /** True while a "Check inbox now" (triageimap://run) triage is in flight. */
  const [triagingImap, setTriagingImap] = useState(false)
  /** Lead keys present just before firing triageimap://run — captured
   * synchronously at click time so the poll loop below can diff against it
   * once the refreshed JSON arrives and find whichever lead is new. */
  const triageImapBeforeKeysRef = useRef<Set<string>>(new Set())
  /** Ticks every second so the "last generated ... ago" clock stays live. */
  const [nowMs, setNowMs] = useState(() => Date.now())
  /** Set when a "N duplicates" badge is clicked — every duplicate group
   * still renders (see DuplicatesSkippedPanel), this just tracks which
   * group to auto-expand + flash so it's easy to spot among the rest. */
  const [duplicatesFocusKey, setDuplicatesFocusKey] = useState<string | null>(null)
  /** Set after jumping from a duplicate's "Go to this lead" link back to
   * the survivor's row — briefly flashes + scrolls to it. */
  const [highlightKey, setHighlightKey] = useState<string | null>(null)

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [])

  useEffect(() => {
    let cancelled = false
    fetchWorkflow()
      .then((payload) => {
        if (!cancelled) {
          setData(payload)
          setError('')
        }
      })
      .catch((err: Error) => {
        if (!cancelled) setError(err.message || String(err))
      })
    return () => {
      cancelled = true
    }
  }, [])

  /** Restore a lead's location from a `#lead-...` URL hash that's already
   * present when the page first loads — e.g. a pasted/bookmarked link a
   * previous "Duplicate of" / "Go to this lead" click produced. Those
   * click handlers (onJumpToSurvivor/onViewDuplicates below) only ever
   * worked while the app was already mounted; a *fresh* navigation
   * straight to that same URL had no equivalent restoration logic, which
   * turned out to be the real explanation behind "the duplicate-of link's
   * address does nothing" reports — they were reloading/pasting the URL,
   * not clicking inside an already-open page, and the browser's native
   * "jump to this id" only fires once at initial load, before React has
   * rendered the target row (or before the right tab/panel is even open).
   * Runs once, the first time `data` loads — not on every later
   * background refresh (which would otherwise yank the user back here
   * every 60s; see BACKGROUND_REFRESH_MS above). */
  const initialHashHandledRef = useRef(false)
  useEffect(() => {
    if (!data || initialHashHandledRef.current) return
    initialHashHandledRef.current = true
    const hash = window.location.hash
    if (!hash.startsWith('#lead-')) return
    const key = findKeyForAnchorId(data, hash.slice(1))
    if (!key) return
    const located = locateLeadFilters(data, key)
    if (!located) return
    // The last #lead- hash survives a refresh. Closed and duplicate leads
    // would switch Section to Closed; a refresh should open on All work.
    if (located.stage === 'archived' || located.stage === 'duplicates_skipped') {
      window.history.replaceState(null, '', window.location.pathname + window.location.search)
      return
    }
    setView('tasks')
    setHighlightKey(key)
    setFilter(located.stage)
    setStatusFilter(located.status)
    scrollToLeadRow(key)
  }, [data])

  useEffect(() => {
    if (!data) return
    const onHash = () => {
      const hash = window.location.hash
      if (!hash.startsWith('#lead-')) return
      const key = findKeyForAnchorId(data, hash.slice(1))
      if (!key) return
      const located = locateLeadFilters(data, key)
      if (!located) return
      setView('tasks')
      setDuplicatesFocusKey(null)
      setHighlightKey(key)
      setFilter(located.stage)
      setStatusFilter(located.status)
      scrollToLeadRow(key)
    }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [data])

  useEffect(() => {
    if (!regenerating && !replyScanningId && !triagingImap) return
    const startedAt = data?.generatedAt || ''
    const scanningAckKey = replyScanningAckKey
    const wasReplyScan = Boolean(replyScanningId)
    const wasImapTriage = triagingImap
    const beforeKeys = wasImapTriage ? triageImapBeforeKeysRef.current : null
    const timeoutMs = wasImapTriage
      ? TRIAGE_IMAP_TIMEOUT_MS
      : wasReplyScan
        ? REPLY_SENT_TIMEOUT_MS
        : REGEN_TIMEOUT_MS
    let cancelled = false
    const deadline = Date.now() + timeoutMs

    const tick = async () => {
      if (cancelled) return
      try {
        const payload = await fetchWorkflow()
        if (cancelled) return
        if (payload.generatedAt && payload.generatedAt !== startedAt) {
          setData(payload)
          setError('')
          setRegenerating(false)
          setReplyScanningId('')
          setReplyScanningAckKey('')
          setTriagingImap(false)
          if (wasReplyScan && scanningAckKey) {
            setReplySentDone((prev) => {
              if (prev[scanningAckKey]) return prev
              const next: Record<string, true> = { ...prev, [scanningAckKey]: true }
              saveReplySentAcks(next)
              return next
            })
          }
          if (wasImapTriage) {
            jumpToNewlyProcessedLead(payload, beforeKeys)
          }
          return
        }
      } catch {
        /* keep spinning until timeout — mid-write 404s are possible */
      }
      if (Date.now() >= deadline) {
        if (!cancelled) {
          setRegenerating(false)
          setReplyScanningId('')
          setReplyScanningAckKey('')
          setTriagingImap(false)
          setError(
            wasImapTriage
              ? 'Check inbox now timed out — is tools/triage-imap-now installed? Or run: python scripts/triage_imap_now.py'
              : wasReplyScan
                ? 'Reply sent timed out — is tools/reply-sent installed? Or run: recruiting-automation/run_comms_fast.sh'
                : 'Regenerate timed out — is tools/refresh-pending installed? Or run: python scripts/render_pending_actions.py --no-rescore',
          )
        }
        return
      }
      window.setTimeout(tick, REGEN_POLL_MS)
    }

    const id = window.setTimeout(tick, REGEN_POLL_MS)
    return () => {
      cancelled = true
      window.clearTimeout(id)
    }
  }, [regenerating, replyScanningId, replyScanningAckKey, triagingImap, data?.generatedAt])

  useEffect(() => {
    if (!highlightKey) return
    // Kept in sync with .lead-highlight's animation-duration in App.css —
    // see that rule's 2026-08-18 comment for why this is 4.5s, not 2.5s.
    const id = window.setTimeout(() => setHighlightKey(null), 4500)
    return () => window.clearTimeout(id)
  }, [highlightKey])

  const busy = regenerating || Boolean(replyScanningId) || triagingImap
  const busyRef = useRef(busy)
  busyRef.current = busy

  /** Row id → click time. A row stays hidden only while the page data predates
   * the click, so it comes back if the helper app never ran. */
  const [hiddenAt, setHiddenAt] = useState<Record<string, number>>({})
  const actionRegenRef = useRef<number | null>(null)
  useEffect(() => () => {
    if (actionRegenRef.current) window.clearTimeout(actionRegenRef.current)
  }, [])
  const generatedAtRef = useRef('')
  generatedAtRef.current = data?.generatedAt || ''
  /** The rows as the list shows them, for onLeadActioned (set below). */
  const shownRowsRef = useRef<MoveRow[]>([])
  /** The lead a row action was for, followed to its new row once the page
   * data is rebuilt (2027-01-01). */
  const followRef = useRef<{ key: string; from: number; name: string; before: string } | null>(null)
  const [moveNote, setMoveNote] = useState<{ key: string; text: string } | null>(null)
  const onLeadActioned = useCallback((itemId: string, hide: boolean) => {
    if (hide) setHiddenAt((prev) => ({ ...prev, [itemId]: Date.now() }))
    if (actionRegenRef.current) window.clearTimeout(actionRegenRef.current)
    const before = generatedAtRef.current
    const follow = followFrom(shownRowsRef.current, itemId)
    followRef.current = follow ? { ...follow, before } : null
    // The helper's CLI rewrites just this lead's card (scripts/refresh_lead_card.py);
    // the regenerating poll picks that up. Full render only if it never lands.
    if (!busyRef.current) {
      setError('')
      setRegenerating(true)
    }
    actionRegenRef.current = window.setTimeout(() => {
      actionRegenRef.current = null
      if (generatedAtRef.current !== before) return
      setRegenerating(true)
      fireCustomUrl(REGEN_HREF)
    }, CARD_PATCH_WAIT_MS)
  }, [])

  // Background auto-refresh (2026-08-18): pending-actions.json is otherwise
  // only fetched once on mount, then again whenever a button-triggered
  // action's own polling loop finishes — so a tab left open across an
  // automation HALT (or its later recovery) can silently show stale
  // scheduleHealth/lead data for hours until the user manually reloads.
  // Paused while `busy`, so it never races the action-specific polling
  // loop above (which does its own fetch-and-diff on a tighter cadence).
  // Also how a left-open tab picks up tier-0 "New message" cards after
  // comms_fast_cycle regenerates JSON (open_ui reloads Chrome when it can;
  // this poll covers the case where the tab was already focused).
  useEffect(() => {
    if (regenerating || replyScanningId || triagingImap) return
    const id = window.setInterval(() => {
      fetchWorkflow()
        .then((payload) => {
          setData(payload)
          setError('')
        })
        .catch(() => {
          /* silent — a transient blip shouldn't interrupt the page; the next tick retries */
        })
    }, BACKGROUND_REFRESH_MS)
    return () => window.clearInterval(id)
  }, [regenerating, replyScanningId, triagingImap])

  /** "N duplicates" badge on any lead row → switch to the Duplicates
   * skipped tab (still showing every group, not just this one), auto-expand
   * this lead's group, and scroll straight to its first duplicate's row.
   *
   * useCallback (2026-08-18 perf pass): this is handed down as a prop to
   * the now-memoized ContactPriorityQueue/DecideApplyStage/ArchivedLeadsPanel
   * (each of which can run to hundreds/thousands of rows) — without a stable
   * identity here, App's 1-second `nowMs` tick would hand those components a
   * "new" callback every render and defeat the memo, re-diffing the entire
   * list every second regardless of whether anything it shows changed. */
  const onViewDuplicates = useCallback((normalizedKey: string, firstDuplicateKey?: string) => {
    setView('tasks')
    setFilter('duplicates_skipped')
    setStatusFilter('any')
    setDuplicatesFocusKey(normalizedKey)
    setHighlightKey(firstDuplicateKey ?? null)
    if (firstDuplicateKey) scrollToLeadRow(firstDuplicateKey)
  }, [])

  /** "Go to this lead" link on a duplicate's card (Duplicates skipped tab)
   * → switch back to wherever the survivor actually lives and flash it.
   * The survivor may have itself since been fully decided (applied →
   * hired/rejected/etc.) and moved out of every active-funnel bucket into
   * the "Archived / decided leads" tab — a real ContactFilter tab (see its
   * 2026-08-18 comment in priorityQueue.ts), so this is just setFilter
   * like any other tab now, not a separately-opened <details>. */
  const onJumpToSurvivor = useCallback((normalizedKey: string) => {
    if (!data) return
    const located = locateLeadFilters(data, normalizedKey)
    if (!located) {
      setError(
        'That lead is no longer tracked in this dashboard at all (removed from the database) — nothing to jump to.',
      )
      return
    }
    setView('tasks')
    setDuplicatesFocusKey(null)
    setHighlightKey(normalizedKey)
    setFilter(located.stage)
    setStatusFilter(located.status)
    scrollToLeadRow(normalizedKey)
  }, [data])

  /** Cross-tab search index (AllTabsToggle, next to every tab's own search
   * box) — the target tab is already known per-entry (buildGlobalSearchIndex),
   * so this doesn't need locateLeadTab's re-derivation like onJumpToSurvivor
   * above. */
  const searchIndex = useMemo(() => (data ? buildGlobalSearchIndex(data) : []), [data])
  const onJumpToResult = useCallback((result: GlobalSearchResult) => {
    if (!data) return
    const located = locateLeadFilters(data, result.normalizedKey)
    setView('tasks')
    setDuplicatesFocusKey(null)
    setHighlightKey(result.normalizedKey)
    setFilter(located?.stage ?? result.tab)
    setStatusFilter(located?.status ?? 'any')
    scrollToLeadRow(result.normalizedKey)
  }, [data])

  const onRegenerate = () => {
    if (busy) return
    setError('')
    setRegenerating(true)
    fireCustomUrl(REGEN_HREF)
  }

  /** Once triageimap://run's refreshed JSON lands, diff its lead set against
   * the snapshot captured at click time and jump straight to whichever lead
   * is newly present — wherever it landed (Contact priority, Decide/apply,
   * or Archived), same locate+scroll+flash machinery as onJumpToSurvivor. */
  const jumpToNewlyProcessedLead = (payload: WorkflowPayload, beforeKeys: Set<string> | null) => {
    const afterKeys = allLeadKeys(payload)
    const newKeys = beforeKeys ? [...afterKeys].filter((k) => !beforeKeys.has(k)) : []
    if (!newKeys.length) {
      setError(
        'Checked shawn.becker@spexture.com — no new lead appeared. The message may not have arrived ' +
          'yet, or it was classified as noise/rejection with nothing to track.',
      )
      return
    }
    const key = newKeys[0]
    const located = locateLeadFilters(payload, key)
    setView('tasks')
    setDuplicatesFocusKey(null)
    setHighlightKey(key)
    if (located) {
      setFilter(located.stage)
      setStatusFilter(located.status)
    }
    scrollToLeadRow(key)
  }

  const onTriageImapNow = () => {
    if (busy) return
    setError('')
    triageImapBeforeKeysRef.current = data ? allLeadKeys(data) : new Set()
    setTriagingImap(true)
    fireCustomUrl(TRIAGE_IMAP_HREF)
  }

  const onReplySent = useCallback(
    (item: ContactPriorityItem) => {
      const ackKey = replyAckKey(item)
      if (busy || replySentDone[ackKey]) return
      setError('')
      setReplyScanningId(item.id)
      setReplyScanningAckKey(ackKey)
      fireCustomUrl(REPLY_SENT_HREF)
    },
    [busy, replySentDone],
  )

  /** Ack key → click time for RecordReply links not yet confirmed by the helper. */
  const [recordPending, setRecordPending] = useState<Record<string, number>>({})
  const onReplyRecorded = useCallback((item: ContactPriorityItem) => {
    const ackKey = replyAckKey(item)
    setRecordPending((prev) => ({ ...prev, [ackKey]: Date.now() }))
  }, [])

  const priorityAll = useMemo(
    () => (data ? buildContactPriorityQueue(data) : []),
    [data],
  )
  const counts = useMemo(() => contactQueueCounts(priorityAll), [priorityAll])
  /** Reply drafts already written for Clarify cards, so a thread opened in
   * Conversations starts from the same text as its card. */
  const cardDrafts = useMemo(() => {
    const drafts: Record<string, string> = {}
    for (const item of priorityAll) {
      if (item.stage === 'clarify' && item.normalizedKey && item.draftReply) {
        drafts[item.normalizedKey] = item.draftReply
      }
    }
    return drafts
  }, [priorityAll])
  const onConversationChanged = useCallback(
    (normalizedKey: string) => onLeadActioned(normalizedKey, false),
    [onLeadActioned],
  )

  // When comms_fast (or Check inbox now) regenerates JSON with tier-0
  // "New message" cards, jump to the top of Task-priority Active work so
  // they are visible without hunting mid-list.
  const seenGeneratedAtRef = useRef('')
  const seenNewMessageKeysRef = useRef<Set<string>>(new Set())
  useEffect(() => {
    const generatedAt = data?.generatedAt || ''
    if (!generatedAt || generatedAt === seenGeneratedAtRef.current) return
    const freshKeys = new Set(
      priorityAll
        .filter((i) => i.todayTier === 0 || i.newMessage)
        .map((i) => i.id || i.normalizedKey || i.messageId || '')
        .filter(Boolean),
    )
    const hasBrandNew = [...freshKeys].some((k) => !seenNewMessageKeysRef.current.has(k))
    seenGeneratedAtRef.current = generatedAt
    seenNewMessageKeysRef.current = freshKeys
    if (!hasBrandNew || leadSort !== 'priority') return
    if (statusFilter !== 'active' && statusFilter !== 'any') setStatusFilter('active')
    if (filter !== 'all' && !String(filter).startsWith('tier-')) setFilter('all')
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }, [data?.generatedAt, priorityAll, leadSort, statusFilter, filter])

  // RecordReply regenerates the page only after Shawn confirms (REQUIREMENTS
  // LOG-5): acknowledge once data generated after the click no longer shows
  // that message as reply-due; give up (no ack) after the timeout.
  useEffect(() => {
    const keys = Object.keys(recordPending)
    if (!keys.length) return
    const generatedMs = Date.parse(data?.generatedAt || '') || 0
    const stillDue = new Set(priorityAll.filter((i) => i.replyDue).map(replyAckKey))
    const confirmed = keys.filter((k) => generatedMs > recordPending[k] && !stillDue.has(k))
    const expired = keys.filter(
      (k) => !confirmed.includes(k) && nowMs - recordPending[k] > RECORD_REPLY_TIMEOUT_MS,
    )
    if (!confirmed.length && !expired.length) return
    if (confirmed.length) {
      setReplySentDone((prev) => {
        const next: Record<string, true> = { ...prev }
        for (const k of confirmed) next[k] = true
        saveReplySentAcks(next)
        return next
      })
    }
    setRecordPending((prev) => {
      const next = { ...prev }
      for (const k of [...confirmed, ...expired]) delete next[k]
      return next
    })
  }, [recordPending, data?.generatedAt, priorityAll, nowMs])

  const recordPendingCount = Object.keys(recordPending).length
  useEffect(() => {
    if (!recordPendingCount) return
    const id = window.setInterval(() => {
      if (busyRef.current) return
      fetchWorkflow()
        .then((payload) => setData(payload))
        .catch(() => {
          /* next tick retries */
        })
    }, RECORD_REPLY_POLL_MS)
    return () => window.clearInterval(id)
  }, [recordPendingCount])
  const byStatus = useMemo(() => statusCounts(priorityAll), [priorityAll])
  const filtered = useMemo(() => {
    const generatedMs = data?.generatedAt ? new Date(data.generatedAt).getTime() : 0
    return sortPriorityQueue(
      filterPriorityQueue(priorityAll, filter, statusFilter, duplicatesFocusKey),
      leadSort,
    ).filter((item) => !(hiddenAt[item.id] && generatedMs < hiddenAt[item.id]))
  }, [priorityAll, filter, statusFilter, duplicatesFocusKey, leadSort, hiddenAt, data?.generatedAt])
  const statusOptions = useMemo(
    () => statusFilterOptions(byStatus, counts.all, priorityAll.length),
    [byStatus, counts.all, priorityAll.length],
  )

  const filterOptions = useMemo(() => {
    if (!data) return []
    const countFor = (stage: ContactFilter) =>
      filterPriorityQueue(priorityAll, stage, statusFilter).length
    return [
      { id: 'all' as ContactFilter, label: 'All work', count: countFor('all') },
      ...sectionOptions(priorityAll).map((s) => ({ ...s, count: countFor(s.id) })),
      { id: 'duplicates_skipped' as const, label: 'Duplicates', count: countFor('duplicates_skipped') },
      { id: 'archived' as const, label: 'Closed', count: countFor('archived') },
    ]
  }, [data, priorityAll, statusFilter])

  const filterLabel =
    filterOptions.find((o) => o.id === filter)?.label || 'All work'

  shownRowsRef.current = filtered
  // Once the rebuilt page data lands, go to the lead's new row and say how
  // it moved: no hard refresh, no scrolling back, no comparing numbers.
  useEffect(() => {
    const follow = followRef.current
    if (!follow || !data || (data.generatedAt || '') === follow.before) return
    followRef.current = null
    let to = rowNumber(filtered, follow.key)
    let otherList = ''
    if (!to) {
      const located = locateLeadFilters(data, follow.key)
      if (located) {
        const rows = sortPriorityQueue(filterPriorityQueue(priorityAll, located.stage, located.status), leadSort)
        to = rowNumber(rows, follow.key)
        otherList = filterOptions.find((o) => o.id === located.stage)?.label || String(located.stage)
        setFilter(located.stage)
        setStatusFilter(located.status)
      }
    }
    const item = priorityAll.find((i) => i.normalizedKey === follow.key)
    const status = item?.status ? LEAD_STATUS_OPTIONS.find((o) => o.value === item.status)?.label || item.status : ''
    setMoveNote({
      key: follow.key,
      text: describeMove({ name: follow.name, from: follow.from, to, section: item?.todayLabel, status, otherList }),
    })
    if (to) {
      setView('tasks')
      setHighlightKey(follow.key)
      scrollToLeadRow(follow.key)
    }
  }, [data, filtered, priorityAll, filterOptions, leadSort])

  const duplicateFocusLabel = duplicatesFocusKey
    ? priorityAll.find((i) => i.normalizedKey === duplicatesFocusKey)?.title ||
      priorityAll.find((i) => i.duplicateOfKey === duplicatesFocusKey)?.duplicateOfTitle ||
      duplicatesFocusKey
    : ''

  return (
    <DeclineReasonsContext.Provider value={data?.declineReasons ?? NO_DECLINE_REASONS}>
    <div className="app">
      {/* The header and Find lead stay on screen however far down the list
          Shawn is, and "/" jumps to the search box (2027-01-01). */}
      <div className="sticky-top">
      <header className="top">
        <div>
          <h1>Pending actions</h1>
        </div>
        <div className="top-meta">
          {data && (
            <>
              <span>{data.totalLeads} leads</span>
              <span>{formatGeneratedAgo(data.generatedAt, nowMs)}</span>
              <span>{formatNextAutoGenerate(data.generatedAt, nowMs)}</span>
            </>
          )}
          <button
            type="button"
            className="btn link regen-btn"
            onClick={onTriageImapNow}
            disabled={busy}
            title="Fully process any new mail at shawn.becker@spexture.com right now (JD resolve, LLM score, package on pursue) instead of waiting for the next tick"
            aria-busy={triagingImap}
          >
            {triagingImap && <span className="regen-spinner" aria-hidden="true" />}
            {triagingImap ? 'Checking inbox…' : 'Check inbox now'}
          </button>
          <button
            type="button"
            className="btn link regen-btn"
            onClick={onRegenerate}
            disabled={busy}
            title="Re-run render_pending_actions.py, then reload JSON in this tab"
            aria-busy={regenerating}
          >
            {regenerating && <span className="regen-spinner" aria-hidden="true" />}
            {regenerating ? 'Regenerating…' : 'Regenerate'}
          </button>
          <button
            type="button"
            className="btn link"
            title="Open the coverage report in a new window"
            onClick={() => {
              window.open('/coverage-report.html', 'coverage-report', 'width=1100,height=900')
            }}
          >
            Coverage report
          </button>
        </div>
      </header>

      <FindLead onOpenLead={onJumpToSurvivor} />
      {moveNote && (
        <div className="move-note" role="status">
          <span>{moveNote.text}</span>
          <button type="button" className="btn link" onClick={() => scrollToLeadRow(moveNote.key)}>
            Show it
          </button>
          <button type="button" className="btn link muted" aria-label="Dismiss" onClick={() => setMoveNote(null)}>
            ×
          </button>
        </div>
      )}
      </div>

      <FindMailSearch onOpenLead={onJumpToSurvivor} />

      {error && (
        <div className="banner error">
          <strong>Problem.</strong> {error}
        </div>
      )}

      <LocalOnlyBanner address={serverLocalOnlyAddress()} />

      {data?.scheduleHealth?.summary && (
        <ScheduleHealthBanner
          level={data.scheduleHealth.level}
          summary={data.scheduleHealth.summary}
          lastOkAtIso={data.scheduleHealth.lastOkAtIso}
          cycleSteps={data.scheduleHealth.cycleSteps}
          nowMs={nowMs}
        />
      )}

      <nav className="view-tabs" aria-label="Page view">
        <button
          type="button"
          className={`filter-chip${view === 'tasks' ? ' active' : ''}`}
          aria-pressed={view === 'tasks'}
          onClick={() => setView('tasks')}
        >
          Task priority
        </button>
        <button
          type="button"
          className={`filter-chip${view === 'conversations' ? ' active' : ''}`}
          aria-pressed={view === 'conversations'}
          onClick={() => setView('conversations')}
          title="Every recruiter thread, LinkedIn and email: read it and write back"
        >
          Conversations
        </button>
      </nav>

      {view === 'conversations' && (
        <section className="contact-priority" aria-label="Conversations">
          <div className="contact-priority-head">
            <div>
              <h2>Conversations</h2>
            </div>
          </div>
          <ConversationsView
            searchIndex={searchIndex}
            cardDrafts={cardDrafts}
            refreshToken={data?.generatedAt}
            onLeadChanged={onConversationChanged}
          />
        </section>
      )}

      {data && view === 'tasks' && (
        <section className="contact-priority" aria-label="Task priority">
          <div className="contact-priority-head">
            <div>
              <h2>Task priority</h2>
            </div>
            <span className="priority-total">{filtered.length} shown</span>
          </div>

          <ContactFilterBar
            stageOptions={filterOptions}
            activeStage={filter}
            onSelectStage={(id) => {
              setFilter(id)
              setDuplicatesFocusKey(null)
              if (
                (id === 'archived' || id === 'duplicates_skipped') &&
                statusFilter === 'active'
              ) {
                setStatusFilter('any')
              }
            }}
            statusOptions={statusOptions}
            activeStatus={statusFilter}
            onSelectStatus={(id) => {
              setStatusFilter(id)
              setDuplicatesFocusKey(null)
              if (id !== 'active' && id !== 'any') setFilter('all')
            }}
            activeSort={leadSort}
            onSelectSort={setLeadSort}
          />

          {duplicatesFocusKey && (
            <p className="hint-line duplicate-filter-banner">
              Showing leads skipped as a duplicate of <strong>{duplicateFocusLabel}</strong>.{' '}
              <button type="button" className="link-button" onClick={() => setDuplicatesFocusKey(null)}>
                Clear
              </button>
            </p>
          )}

          <ContactPriorityQueue
            declineReasons={data.declineReasons}
            declineClosing={data.declineClosing}
            onLeadActioned={onLeadActioned}
            items={filtered}
            filterLabel={filterLabel}
            onReplySent={onReplySent}
            onReplyRecorded={onReplyRecorded}
            replyRecordPending={recordPending}
            replySentDone={replySentDone}
            replyScanningId={replyScanningId}
            replyScanBusy={busy}
            onViewDuplicates={onViewDuplicates}
            onJumpToSurvivor={onJumpToSurvivor}
            highlightKey={highlightKey}
            searchIndex={searchIndex}
            onJumpToResult={onJumpToResult}
            showTierHeadings={leadSort === 'priority' && !duplicatesFocusKey}
          />
        </section>
      )}

      {!data && !error && <p className="loading">Loading workflow…</p>}

      {/* Fixed, always rendered regardless of `filter` — every tab (Contact
       * priority, Decide/apply, Duplicates skipped, Archived/decided) can
       * run to a very long list, and there's otherwise no way back to the
       * tab bar / header short of scrolling all the way back up by hand.
       * Instant, not smooth — same reasoning as scrollToLeadRow (links.ts):
       * the point is the tab bar becomes clickable immediately, not
       * eventually once a multi-second scroll animation finishes. */}
      <button
        type="button"
        className="back-to-top"
        onClick={() => {
          window.scrollTo({ top: 0, behavior: 'auto' })
          // .contact-priority scrolls internally (max-height + overflow:
          // auto — see App.css) independently of the window, so a long list
          // scrolled deep in-panel left the tab bar/head off-screen even
          // after the window-level scroll above landed at the top. Reset
          // that inner scrollTop too (2026-08-18).
          document.querySelector('.contact-priority')?.scrollTo({ top: 0, behavior: 'auto' })
        }}
        title="Scroll back to the top — filters and search"
      >
        ↑ Back to top
      </button>
    </div>
    </DeclineReasonsContext.Provider>
  )
}
