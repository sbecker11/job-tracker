import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChannelBadge } from './ChannelBadge'
import { ConversationThread } from './ConversationThread'
import { LEAD_STATUS_OPTIONS } from './ManageLeadStatus'
import {
  fetchThread,
  fetchThreads,
  filterThreads,
  formatMessageTime,
  isSkippedThread,
  leadsWithoutThread,
  type OpenThread,
  type ThreadSummary,
} from '../lib/conversations'
import type { GlobalSearchResult } from '../priorityQueue'

/** A helper app (status change, saved contact) writes after the click returns. */
const HELPER_WRITE_WAIT_MS = 3_000

function statusLabel(status: string): string {
  return LEAD_STATUS_OPTIONS.find((o) => o.value === status)?.label || status
}

interface Props {
  /** Every lead on the page, so a lead with no conversation yet can be opened. */
  searchIndex: GlobalSearchResult[]
  /** Reply drafts already written for leads whose card says a reply is due, by lead key. */
  cardDrafts?: Record<string, string>
  /** Changes when the page data is regenerated; the list is read again. */
  refreshToken?: string
  /** A message was logged or a lead changed, so the cards need updating too. */
  onLeadChanged?: (normalizedKey: string) => void
  loadThreads?: () => Promise<ThreadSummary[]>
  loadThread?: (normalizedKey: string) => Promise<OpenThread>
  /** Posts a logged-send link to the local API (tests pass a stub). */
  save?: (href: string) => Promise<void>
}

/** Every recruiter thread, LinkedIn and email, newest first (REQUIREMENTS
 * CONV-2). Opening one shows the whole conversation and the message form.
 * Memoized: App re-renders every second for its clock. */
export const ConversationsView = memo(function ConversationsView({
  searchIndex,
  cardDrafts,
  refreshToken,
  onLeadChanged,
  loadThreads = fetchThreads,
  loadThread = fetchThread,
  save,
}: Props) {
  const [threads, setThreads] = useState<ThreadSummary[] | null>(null)
  const [error, setError] = useState('')
  const [query, setQuery] = useState('')
  const [unansweredOnly, setUnansweredOnly] = useState(false)
  const [openKey, setOpenKey] = useState('')
  const [open, setOpen] = useState<OpenThread | null>(null)
  const [openError, setOpenError] = useState('')
  const openKeyRef = useRef('')
  openKeyRef.current = openKey

  const reloadList = useCallback(() => {
    loadThreads()
      .then((list) => {
        setThreads(list)
        setError('')
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Could not load conversations.'))
  }, [loadThreads])

  const reloadOpen = useCallback(
    (key: string) => {
      if (!key) return
      loadThread(key)
        .then((result) => {
          if (openKeyRef.current !== key) return
          setOpen(result)
          setOpenError('')
        })
        .catch((err: unknown) => {
          if (openKeyRef.current !== key) return
          setOpenError(err instanceof Error ? err.message : 'Could not load that conversation.')
        })
    },
    [loadThread],
  )

  useEffect(() => {
    reloadList()
    reloadOpen(openKeyRef.current)
  }, [reloadList, reloadOpen, refreshToken])

  const timerRef = useRef<number | null>(null)
  useEffect(
    () => () => {
      if (timerRef.current) window.clearTimeout(timerRef.current)
    },
    [],
  )

  const openThread = (key: string) => {
    if (key === openKey) return
    setOpenKey(key)
    openKeyRef.current = key
    setOpen(null)
    setOpenError('')
    reloadOpen(key)
  }

  const onChanged = () => {
    const key = openKeyRef.current
    reloadList()
    reloadOpen(key)
    onLeadChanged?.(key)
    if (timerRef.current) window.clearTimeout(timerRef.current)
    timerRef.current = window.setTimeout(() => {
      reloadList()
      reloadOpen(openKeyRef.current)
    }, HELPER_WRITE_WAIT_MS)
  }

  const shown = useMemo(
    () => filterThreads(threads ?? [], query, unansweredOnly),
    [threads, query, unansweredOnly],
  )
  const others = useMemo(
    () => leadsWithoutThread(searchIndex, threads ?? [], query),
    [searchIndex, threads, query],
  )
  const unansweredCount = useMemo(() => (threads ?? []).filter((t) => t.unanswered).length, [threads])

  return (
    <div className="conversations">
      <div className="conversations-list">
        <div className="list-filters">
          <input
            type="search"
            className="conversations-filter"
            placeholder="Filter by company, role, contact or status"
            aria-label="Filter conversations"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <label className="status-filter">
            <input
              type="checkbox"
              checked={unansweredOnly}
              onChange={(e) => setUnansweredOnly(e.target.checked)}
            />
            <span>Unanswered only ({unansweredCount})</span>
          </label>
          <button type="button" className="btn link" onClick={reloadList} title="Read the conversations again">
            Refresh
          </button>
        </div>

        {error && (
          <div className="banner error" role="alert">
            <strong>Problem.</strong> {error}
          </div>
        )}
        {!threads && !error && <p className="loading">Loading conversations…</p>}
        {threads && (
          <p className="hint-line">
            {shown.length} of {threads.length} conversations, newest first
          </p>
        )}

        <ul className="thread-list">
          {shown.map((t) => (
            <li key={t.normalizedKey}>
              <button
                type="button"
                className={`thread-row${t.normalizedKey === openKey ? ' open' : ''}${t.unanswered ? ' unanswered' : ''}`}
                aria-pressed={t.normalizedKey === openKey}
                onClick={() => openThread(t.normalizedKey)}
              >
                <span className="thread-row-top">
                  <span className="thread-row-name">{t.contactName || t.company}</span>
                  <ChannelBadge channel={t.channel} />
                </span>
                <span className="thread-row-lead">
                  {t.company} — {t.title}
                </span>
                <span className="thread-row-meta">
                  {t.newestDirection === 'inbound' ? 'They wrote' : t.newestDirection === 'outbound' ? 'You wrote' : 'No messages'}
                  {t.newestAt ? ` · ${formatMessageTime(t.newestAt)}` : ''} · {statusLabel(t.status)}
                </span>
                <span className="thread-row-chips">
                  {t.unanswered && <span className="pkg-chip reply-due">Unanswered</span>}
                  {isSkippedThread(t) && <span className="pkg-chip missing">Skipped lead</span>}
                  {t.textMissingCount > 0 && (
                    <span className="pkg-chip their-reply" title="A LinkedIn reply of yours was inferred; its text is not recorded">
                      Reply text missing
                    </span>
                  )}
                </span>
              </button>
            </li>
          ))}
        </ul>
        {threads && !shown.length && <p className="empty-hint">No conversation matches that filter.</p>}

        {others.length > 0 && (
          <div className="thread-others">
            <p className="manage-lead-section-title">Leads with no conversation yet</p>
            <ul className="thread-list">
              {others.map((lead) => (
                <li key={lead.normalizedKey}>
                  <button
                    type="button"
                    className={`thread-row${lead.normalizedKey === openKey ? ' open' : ''}`}
                    aria-pressed={lead.normalizedKey === openKey}
                    onClick={() => openThread(lead.normalizedKey)}
                  >
                    <span className="thread-row-top">
                      <span className="thread-row-name">{lead.recruiterName || lead.company}</span>
                    </span>
                    <span className="thread-row-lead">
                      {lead.company} — {lead.title}
                    </span>
                    <span className="thread-row-meta">
                      Write the first message{lead.status ? ` · ${statusLabel(lead.status)}` : ''}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      <div className="conversations-open">
        {openError && (
          <div className="banner error" role="alert">
            <strong>Problem.</strong> {openError}
          </div>
        )}
        {!openKey && <p className="empty-hint">Choose a conversation to read it and write back.</p>}
        {openKey && !open && !openError && <p className="loading">Loading conversation…</p>}
        {open && open.thread.normalizedKey === openKey && (
          <ConversationThread
            key={openKey}
            thread={open.thread}
            compose={open.compose}
            cardDraft={open.thread.unanswered ? cardDrafts?.[openKey] : undefined}
            onChanged={onChanged}
            save={save}
          />
        )}
      </div>
    </div>
  )
})
