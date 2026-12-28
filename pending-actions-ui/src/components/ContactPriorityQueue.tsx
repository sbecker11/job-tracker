import { useVirtualizer } from '@tanstack/react-virtual'
import { memo, useEffect, useMemo, useRef, useState } from 'react'
import { ChannelBadge } from './ChannelBadge'
import { DuplicateBadge } from './DuplicateBadge'
import type { DeclineReason } from '../types'
import { CLOSED_STATUSES, LEAD_STATUS_OPTIONS, ManageLeadForm, type MessageTarget } from './ManageLeadStatus'
import {
  EMPTY_REPLY_PLAN,
  formatDecidedAt,
  helperQuery,
  leadAnchorHref,
  leadAnchorId,
  leadStatusUrl,
  recordReplyUrl,
  revealFolderUrl,
  sendRoutes,
} from '../lib/links'
import { HistoryLink } from './HistoryLink'
import { UnmatchedDecline } from './UnmatchedDecline'
import { MessageActions, type MessageActionsProps } from './MessageActions'
import { addressName } from '../lib/greeting'
import {
  replyAckKey,
  matchesSearch,
  searchGlobalIndex,
  type ContactPriorityItem,
  type GlobalSearchResult,
} from '../priorityQueue'

/** Rough starting estimate (collapsed row: rank + title/badges row + next-
 * action line + meta line, plus padding) — corrected per-row once rendered
 * via rowVirtualizer.measureElement, so "Show steps" expand/collapse still
 * lays out correctly (2026-08-18 perf pass, same approach as
 * ArchivedLeadsPanel's table virtualization). */
const ESTIMATED_ROW_HEIGHT = 132
/** Baked into each row's measured height as reserved trailing space, since
 * absolutely-positioned virtualized items can't use the previous flex
 * `gap: 8px` (that only applies to in-flow siblings). */
const ROW_GAP = 8

const STAGE_LABEL: Record<string, string> = {
  clarify: 'Clarify',
  send_resume: 'Send résumé',
  wait_schedule: 'Wait / schedule',
  decide_apply: 'Decide / apply',
  duplicates_skipped: 'Duplicate',
  archived: 'Closed',
}

const DECIDE_BUCKET_LABEL: Record<string, string> = {
  readyToApply: 'Ready to apply',
  needsDecision: 'Needs decision',
  needsDecisionForced: 'Forced review',
  awaitingLlmReview: 'Awaiting LLM',
  jdUnresolved: 'JD unresolved',
}

function statusLabel(status?: string): string {
  if (!status) return ''
  return LEAD_STATUS_OPTIONS.find((o) => o.value === status)?.label || status
}

async function copyText(text: string) {
  await navigator.clipboard.writeText(text)
}

function dismissUrl(item: ContactPriorityItem): string | null {
  if (item.stage !== 'clarify') return null
  const kind = item.normalizedKey ? 'lead' : item.kind === 'unmatched' ? 'unmatched' : 'lead'
  return `dlr://dismiss?${helperQuery({ kind, key: item.normalizedKey, message_id: item.messageId })}`
}

/** Shown over the empty reply box of a card that came with no generated draft.
 * Message sent? logs the exact text, so the box is where that text comes from. */
const NO_DRAFT_HINT = 'No generated draft — write your reply here, or paste what you sent.'

/** Message sent? wiring for a Clarify detail card: RecordReply for LinkedIn
 * unmatched, a logged reply for leads, else a Sent-folder scan. */
function clarifySentProps(
  item: ContactPriorityItem,
  text: string,
  ctx: {
    recordable: boolean
    onReplyRecorded?: (item: ContactPriorityItem) => void
    onReplySent?: (item: ContactPriorityItem) => void
    onLeadActioned?: (itemId: string, hide: boolean) => void
    acknowledged: boolean
    busy: boolean
    /** The page is regenerating, scanning or checking the inbox: it drops a scan request. */
    pageBusy: boolean
  },
): Pick<MessageActionsProps, 'messageSentHref' | 'onMessageSent' | 'messageSentDone' | 'messageSentBusy'> {
  // These two log the exact text (LOG-1), and the server refuses a send with
  // none. With an empty box there is nothing to log, so the button stays off
  // until something is written or pasted (a card with no generated draft).
  const hasText = Boolean(text.trim())
  if (ctx.recordable && item.messageId) {
    return {
      messageSentHref: hasText ? recordReplyUrl(item.messageId, item.recruiterName || '', text) : undefined,
      onMessageSent: hasText ? () => ctx.onReplyRecorded?.(item) : undefined,
      messageSentDone: ctx.acknowledged,
      messageSentBusy: ctx.busy,
    }
  }
  if (item.normalizedKey) {
    return {
      messageSentHref: hasText
        ? leadStatusUrl(item.normalizedKey, item.status || 'new', '', {
            channel: item.channel === 'linkedin' ? 'linkedin' : 'email',
            message: text,
          })
        : undefined,
      onMessageSent: hasText ? () => ctx.onLeadActioned?.(item.id, true) : undefined,
    }
  }
  return {
    // Off while the page is busy: App ignores the request then, and the
    // button would show a tick for a Sent scan that never ran.
    onMessageSent: ctx.onReplySent && !ctx.pageBusy ? () => ctx.onReplySent!(item) : undefined,
    messageSentDone: ctx.acknowledged,
    messageSentBusy: ctx.busy,
  }
}

/** The shared Copy / Send / Message sent? / Package sent? row for a card's own
 * detail, with the card's other routes as secondary links underneath. */
function DetailMessageActions({
  item,
  text,
  onTextChange,
  ...rest
}: { item: ContactPriorityItem; text: string; onTextChange: (t: string) => void } & Pick<
  MessageActionsProps,
  | 'messageSentHref'
  | 'onMessageSent'
  | 'messageSentDone'
  | 'messageSentBusy'
  | 'packageSentHref'
  | 'onPackageSent'
  | 'packageFolder'
>) {
  const routes = sendRoutes(messageTarget(item)).filter((r) => !r.sendsAndLogs)
  // Picking a secondary email route makes it the main one, so it is sent from
  // the page like any other email (REQUIREMENTS ROUTE-9).
  const [picked, setPicked] = useState('')
  const routeKey = (r: (typeof routes)[number]) => `${r.how}:${r.to}`
  const route = routes.find((r) => routeKey(r) === picked) ?? routes[0]
  const others = routes.filter((r) => r !== route)
  return (
    <>
      <MessageActions
        text={text}
        onTextChange={onTextChange}
        quality={{
          theirMessage: item.messageBody || '',
          firstName: addressName(item.recruiterName || ''),
          kind: 'reply',
        }}
        route={route}
        {...rest}
      />
      {others.length > 0 && (
        <div className="actions secondary-actions">
          {others.map((r) =>
            r.email ? (
              <button
                key={routeKey(r)}
                type="button"
                className="btn link"
                title={r.step}
                onClick={() => setPicked(routeKey(r))}
              >
                {r.button}
              </button>
            ) : (
              <a
                key={routeKey(r)}
                className="btn link"
                href={r.href(text)}
                target="_blank"
                rel="noreferrer"
                title={r.step}
                onClick={() => {
                  if (!r.prefilled && text) void copyText(text)
                }}
              >
                {r.button}
                {r.note ? ` — ${r.note}` : ''}
              </a>
            ),
          )}
        </div>
      )}
    </>
  )
}

/** Package sent? only when the résumé package is on disk and not yet marked sent. */
function packageSentHref(item: ContactPriorityItem): string | undefined {
  if (!item.normalizedKey || !item.packageReady || item.packageSent) return undefined
  return markSentHref(item) || undefined
}

function messageTarget(item: ContactPriorityItem): MessageTarget {
  const plan = item.replyPlan ?? EMPTY_REPLY_PLAN
  return {
    plan,
    sender: {
      messageText: item.messageBody,
      name: plan.recipient.name || item.recruiterName,
      email: plan.recipient.email,
      phone: plan.recipient.phone,
      company: item.company,
      title: item.title,
    },
  }
}

/** First dialable number in a free-text phone field ("551-325-2207 (mobile) / …"). */
function telHref(phone: string | undefined): string | null {
  const first = (phone || '').match(/\+?\d[\d\s().-]{6,}\d/)
  if (!first) return null
  return `tel:${first[0].replace(/[^\d+]/g, '')}`
}

function markSentHref(item: ContactPriorityItem): string | null {
  if (item.markSentUrl) return item.markSentUrl
  if (!item.normalizedKey) return null
  const channel = item.channel === 'linkedin' ? 'linkedin' : 'email'
  return `mps://mark?${helperQuery({ key: item.normalizedKey, channel })}`
}

interface Props {
  items: ContactPriorityItem[]
  filterLabel: string
  onReplySent?: (item: ContactPriorityItem) => void
  /** Unmatched LinkedIn card: Reply sent opened RecordReply — mark it locally. */
  onReplyRecorded?: (item: ContactPriorityItem) => void
  /** Keys from replyAckKey — locked after a successful scan for that inbound. */
  replySentDone?: Record<string, true>
  /** Ack keys whose RecordReply confirm hasn't come back yet. */
  replyRecordPending?: Record<string, number>
  replyScanningId?: string
  /** App's `busy`: a Sent-scan request made now would be dropped. */
  replyScanBusy?: boolean
  /** Switch to the Duplicates filter, focused on this lead's group. */
  onViewDuplicates?: (normalizedKey: string, firstDuplicateKey?: string) => void
  onJumpToSurvivor?: (normalizedKey: string) => void
  /** Briefly flash + scroll to the row for this key (set after jumping in
   * from the Duplicates skipped tab's "Duplicate of" link). */
  highlightKey?: string | null
  /** Cross-tab search — see AllTabsToggle. */
  searchIndex?: GlobalSearchResult[]
  onJumpToResult?: (result: GlobalSearchResult) => void
  /** Group rows under "Reply to recruiter" / "Apply" / … headings (priority sort only). */
  showTierHeadings?: boolean
  /** Canned "no thank you" reasons + closing for the Decline form. */
  declineReasons?: DeclineReason[]
  declineClosing?: string
  /** A Decline / Dismiss / Manage-lead link was clicked on this row; `hide`
   * drops the row until newer page data arrives. */
  onLeadActioned?: (itemId: string, hide: boolean) => void
}

const NO_DECLINE_REASONS: DeclineReason[] = []
/** Statuses that take a lead off the action list, so Save hides its row at once. */
const CLOSING_STATUSES = new Set(CLOSED_STATUSES)

function reopenUrl(item: ContactPriorityItem): string | null {
  if (!item.normalizedKey) return null
  if (item.postDecline) {
    return leadStatusUrl(item.normalizedKey, 'pursued', 'Reopened after recruiter replied to decline')
  }
  if (item.afterSkip) {
    return leadStatusUrl(item.normalizedKey, 'pursued', 'Reopened after a recruiter wrote on a skipped lead')
  }
  return null
}

// Memoized: this list can run to hundreds of rows, and App re-renders every
// second to keep the "last generated ... ago" clock live — without memo,
// every one of those ticks would re-render and re-diff the entire list even
// though its own props never changed (2026-08-18 perf pass).
export const ContactPriorityQueue = memo(function ContactPriorityQueue({
  items,
  filterLabel,
  onReplySent,
  onReplyRecorded,
  replySentDone = {},
  replyRecordPending = {},
  replyScanningId = '',
  replyScanBusy = false,
  onViewDuplicates,
  onJumpToSurvivor,
  highlightKey,
  searchIndex = [],
  onJumpToResult,
  showTierHeadings = false,
  declineReasons = NO_DECLINE_REASONS,
  declineClosing = '',
  onLeadActioned,
}: Props) {
  const [expandedId, setExpandedId] = useState('')
  const [leadPanel, setLeadPanel] = useState<{ id: string; kind: 'manage' } | null>(null)
  const toggleLeadPanel = (id: string, kind: 'manage') =>
    setLeadPanel((cur) => (cur?.id === id && cur.kind === kind ? null : { id, kind }))
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const draftOf = (it: ContactPriorityItem) => drafts[it.id] ?? it.draftReply ?? ''
  const [query, setQuery] = useState('')

  // Clears a stale search term when a jump-to-lead arrives for a row the
  // current query would otherwise hide (2026-08-19, same pattern as
  // ArchivedLeadsPanel's highlight-vs-filter reset below).
  // `items` is a dependency so a jump whose row only arrives with the next
  // refresh still clears the search; `clearedForJump` makes that happen once
  // per jump, so a refresh during the highlight does not wipe what was typed
  // after it.
  const clearedForJump = useRef<string | null>(null)
  useEffect(() => {
    if (!highlightKey) {
      clearedForJump.current = null
      return
    }
    if (clearedForJump.current === highlightKey) return
    if (!items.some((item) => item.normalizedKey === highlightKey)) return
    clearedForJump.current = highlightKey
    setQuery('')
  }, [highlightKey, items])

  const visibleItems = useMemo(() => {
    if (!query.trim()) return items
    return items.filter((item) =>
      matchesSearch(
        [item.company, item.title, item.recruiterName, item.recruiterEmail, item.recruiterPhone],
        query,
      ),
    )
  }, [items, query])

  const outsideMatches = useMemo(() => {
    const q = query.trim()
    if (!q || !onJumpToResult) return []
    const inList = new Set(items.map((i) => i.normalizedKey).filter(Boolean) as string[])
    return searchGlobalIndex(searchIndex, q).filter((r) => !inList.has(r.normalizedKey))
  }, [query, items, searchIndex, onJumpToResult])

  // 2026-08-18 perf pass: "All contact" alone can run to 500+ rows — same
  // virtualization approach as ArchivedLeadsPanel's table (bounded-height,
  // independently-scrolling box; only rows currently in view + overscan are
  // mounted). Rows here vary in height a lot more (collapsed vs. "Show
  // steps" expanded), so this relies more heavily on measureElement's
  // automatic ResizeObserver-driven remeasurement than the archived table
  // does.
  const scrollElRef = useRef<HTMLDivElement>(null)
  const rowVirtualizer = useVirtualizer({
    count: visibleItems.length,
    getScrollElement: () => scrollElRef.current,
    estimateSize: () => ESTIMATED_ROW_HEIGHT,
    overscan: 8,
  })

  // Single effect owning all "where should this list be scrolled to right
  // now" decisions — jump-to-target takes priority, falling back to
  // resetting scroll on a tab/filter switch (so a much shorter list doesn't
  // start scrolled past its own end). These *must* live in one effect, not
  // two separate ones: a "jump to lead" always changes filterLabel (it's
  // only reachable by switching tabs into this component fresh) and
  // highlightKey together in the same commit, so a second, later-declared
  // effect resetting to top on filterLabel would run right after this one's
  // scrollToIndex and silently undo it every time (2026-08-18, found while
  // verifying the "All contact" virtualization — a genuine race, not a
  // testing/animation-timing artifact). Deliberately omits `items` from the
  // dep array — it's read fresh via closure regardless, and including it
  // would also re-run (and reset scroll) on every 60s background refresh
  // even when neither the tab nor the highlight target changed.
  //
  // The highlight ends by itself 4.5s after a jump (App clears highlightKey).
  // That alone must not move the list: it used to scroll back to the top just
  // as Shawn reached for the card's Follow up button (2026-12-28).
  const scrollDepsRef = useRef<{ highlightKey: string | null | undefined; filterLabel: string; query: string } | null>(
    null,
  )
  useEffect(() => {
    const prev = scrollDepsRef.current
    scrollDepsRef.current = { highlightKey, filterLabel, query }
    if (
      !highlightKey &&
      prev &&
      prev.highlightKey &&
      prev.filterLabel === filterLabel &&
      prev.query === query
    ) {
      return
    }
    if (highlightKey) {
      const index = visibleItems.findIndex((item) => item.normalizedKey === highlightKey)
      if (index >= 0) {
        rowVirtualizer.scrollToIndex(index, { align: 'center' })
        return
      }
    }
    scrollElRef.current?.scrollTo({ top: 0 })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightKey, filterLabel, query, rowVirtualizer])

  return (
    <div>
      <div className="archive-controls">
        <input
          className="archive-search"
          type="search"
          placeholder="Search company, title, recruiter, email, or phone…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        {outsideMatches.length > 0 && onJumpToResult && (
          <div className="global-search-results">
            <p className="global-search-empty">
              {outsideMatches.length} match{outsideMatches.length === 1 ? '' : 'es'} hidden by the
              current filters
            </p>
            <ul>
              {outsideMatches.map((r) => (
                <li key={r.normalizedKey}>
                  <button
                    type="button"
                    className="global-search-result"
                    onClick={() => onJumpToResult(r)}
                  >
                    <span className="global-search-result-main">
                      {r.title} @ {r.company}
                    </span>
                    <span className="global-search-result-meta">
                      {STAGE_LABEL[r.tab] || r.tab}
                      {r.status ? ` · ${statusLabel(r.status)}` : ''}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
      {!items.length ? (
        <p className="empty-hint">
          No matching leads in {filterLabel.toLowerCase()} — change Section or Status, or
          you&apos;re clear on this slice.
        </p>
      ) : !visibleItems.length ? (
        <p className="empty-hint">No {filterLabel.toLowerCase()} leads match &quot;{query}&quot;.</p>
      ) : (
      <div className="priority-list-scroll" ref={scrollElRef}>
      <ol className="priority-list" style={{ position: 'relative', height: rowVirtualizer.getTotalSize() }}>
        {rowVirtualizer.getVirtualItems().map((virtualRow) => {
          const item = visibleItems[virtualRow.index]
          const index = virtualRow.index
        const open = expandedId === item.id
        const companyHref = revealFolderUrl(item.companyFolderPath)
        const titleHref = revealFolderUrl(item.folderPath)
        const companyText = /^company_tbd$/i.test(item.company || '') ? 'Unknown company' : item.company || ''
        const titleText = item.title || ''
        const fallbackName = item.recruiterName || '(unnamed lead)'
        // Clarify rows with a lead record reply from Manage lead; keyless
        // ones (unmatched InMails) keep Copy reply / Show steps / Reply sent.
        // A JD-unresolved lead with a recruiter to ask gets a Request JD draft
        // (2026-12-18); it opens in the same reply panel as a Clarify reply.
        const jdRequest = item.decideBucket === 'jdUnresolved' && Boolean(item.normalizedKey && item.draftReply)
        const replyInPanel = (item.stage === 'clarify' || jdRequest) && Boolean(item.normalizedKey && item.draftReply)
        // LinkedIn never emails back what Shawn sends, so unmatched LinkedIn
        // cards record the reply through RecordReply instead of a Sent scan.
        const recordable =
          item.kind === 'unmatched' &&
          Boolean(item.messageId) &&
          (item.channel === 'linkedin' || Boolean(item.emailIsLinkedInRelay))
        const followupInPanel =
          item.stage === 'wait_schedule' &&
          Boolean(item.followUpDue && item.normalizedKey && item.followupDraft) &&
          !item.staleActive &&
          !item.reopened
        const route = replyInPanel || followupInPanel ? sendRoutes(messageTarget(item))[0] : undefined
        const who = item.recruiterName || 'The recruiter'
        const replyDays = item.unansweredDays ?? item.ageDays
        const panelStatus = jdRequest
          ? `No full job description yet — ask ${who === 'The recruiter' ? 'the recruiter' : who} for it`
          : replyInPanel || (recordable && item.replyDue)
          ? `${who} is waiting on you${replyDays != null ? ` (${replyDays}d)` : ''}`
          : `No reply from ${who === 'The recruiter' ? 'the recruiter' : who} in ${item.waitingDays ?? '?'}d — time to follow up`
        const showStatus = replyInPanel || followupInPanel || Boolean(recordable && item.replyDue)
        const sendTo = route
          ? `${route.how === 'text' || route.how === 'email' ? `${who} · ${route.how} ${route.to}` : `${who} · ${route.how}`}${
              item.resolvedVia && route.to === item.resolvedEmail ? ` (found via ${item.resolvedVia})` : ''
            }`
          : `${who} — no email, LinkedIn or phone on file`
        const nextAction = `Next: ${(
          item.nextAction ||
          item.actionHint ||
          'See the stage chip and use the buttons on the right.'
        ).replace(/^\s*YOUR ACTION:\s*/i, '')}`
        const ackKey = replyAckKey(item)
        const replyAcknowledged = Boolean(replySentDone[ackKey])
        const replyRecording = Boolean(replyRecordPending[ackKey]) && !replyAcknowledged
        const replyScanning = replyScanningId === item.id
        const showDetail = open && (item.stage === 'clarify' || item.stage === 'send_resume')
        const highlighted = Boolean(item.normalizedKey) && item.normalizedKey === highlightKey
        const canDecline =
          !item.postDecline &&
          Boolean(item.normalizedKey && item.declineGreeting && declineReasons.length)
        const panelKind = leadPanel?.id === item.id ? leadPanel.kind : null
        const tierHeading =
          showTierHeadings &&
          item.todayLabel &&
          (index === 0 || visibleItems[index - 1].todayTier !== item.todayTier)
            ? item.todayLabel
            : ''
        const phoneHref = telHref(item.recruiterPhone)
        // CARD-22: every card's first control is its primary action, and the
        // card's STATE alone picks the label — never whether a draft or lead
        // record happens to exist yet. Reply/Follow up open the Manage panel
        // when it holds the draft, else the steps detail; same label either way.
        const panelFirst = replyInPanel || followupInPanel
        const primaryVerb = jdRequest
          ? 'Request JD'
          : item.stage === 'send_resume'
            ? 'Apply'
            : followupInPanel
              ? 'Follow up'
              : item.stage === 'clarify'
                ? 'Reply'
                : null
        const primaryOpen = panelFirst ? panelKind === 'manage' : open
        // A package-ready lead's next step IS the posting, so it leads the bar.
        const applyIsPrimary = !primaryVerb && item.decideBucket === 'readyToApply' && Boolean(item.applyUrl)
        const primaryButton = primaryVerb ? (
          <button
            type="button"
            className="btn primary"
            data-primary=""
            aria-expanded={primaryOpen}
            onClick={() => (panelFirst ? toggleLeadPanel(item.id, 'manage') : setExpandedId(open ? '' : item.id))}
          >
            {`${primaryVerb} ${primaryOpen ? '▲' : '▾'}`}
          </button>
        ) : applyIsPrimary ? (
          <a className="btn primary" data-primary="" href={item.applyUrl} target="_blank" rel="noreferrer">
            Apply ↗
          </a>
        ) : item.stage === 'wait_schedule' && !item.followUpDue ? (
          <span className="btn disabled" data-primary="">
            No send — waiting
          </span>
        ) : null
        const manageButton =
          item.normalizedKey && !panelFirst ? (
            <button type="button" className="btn link muted" onClick={() => toggleLeadPanel(item.id, 'manage')}>
              {`Manage lead ${panelKind === 'manage' ? '▲' : '▾'}`}
            </button>
          ) : null
        return (
          <li
            key={item.id}
            id={item.normalizedKey ? leadAnchorId(item.normalizedKey) : undefined}
            data-lead-key={item.normalizedKey || undefined}
            data-index={virtualRow.index}
            ref={rowVirtualizer.measureElement}
            className="priority-row-slot"
            style={{
              position: 'absolute',
              top: 0,
              left: 0,
              right: 0,
              transform: `translateY(${virtualRow.start}px)`,
              paddingBottom: ROW_GAP,
            }}
          >
          {tierHeading && (
            <h3 className={`today-tier-heading today-tier-${item.todayTier}`}>{tierHeading}</h3>
          )}
          <div
            className={`priority-row${open ? ' open' : ''}${item.followUpDue && item.todayTier !== 9 ? ' follow-up-due' : ''}${item.replyDue ? ' reply-due' : ''}${item.theirReply ? ' their-reply' : ''}${item.todayTier === 9 ? ' probably-dead' : ''}${highlighted ? ' lead-highlight' : ''}`}
          >
            <div className="priority-main">
              <span className="priority-rank" aria-label={`Priority ${index + 1}`}>
                {index + 1}
              </span>
              <div className="priority-body">
                <div className="priority-title-row">
                  <strong className="priority-lead">
                    {companyText || titleText ? (
                      <>
                        {companyText ? (
                          companyHref ? (
                            <a
                              className="company-link"
                              href={companyHref}
                              title="Open company folder in Finder"
                            >
                              {companyText}
                            </a>
                          ) : (
                            companyText
                          )
                        ) : null}
                        {companyText && titleText ? ' — ' : ''}
                        {titleText ? (
                          titleHref ? (
                            <a
                              className="title-link"
                              href={titleHref}
                              title="Open this role's folder in Finder"
                            >
                              {titleText}
                            </a>
                          ) : (
                            titleText
                          )
                        ) : null}
                      </>
                    ) : (
                      fallbackName
                    )}
                  </strong>
                  <span className={`stage-chip stage-${item.stage}`}>
                    {item.decideBucket
                      ? DECIDE_BUCKET_LABEL[item.decideBucket] || STAGE_LABEL[item.stage]
                      : STAGE_LABEL[item.stage] || item.stage}
                  </span>
                  {item.status && (
                    <span className="stage-chip stage-status">{statusLabel(item.status)}</span>
                  )}
                  {item.matchPct != null && (
                    <span className="stage-chip">{item.matchPct}% match</span>
                  )}
                  {item.verdict && (
                    <span className="stage-chip">{item.verdict}</span>
                  )}
                  {item.normalizedKey && (
                    <DuplicateBadge
                      count={item.duplicateCount}
                      firstDuplicateKey={item.duplicateKeys?.[0]}
                      onView={
                        onViewDuplicates
                          ? () => onViewDuplicates(item.normalizedKey!, item.duplicateKeys?.[0])
                          : undefined
                      }
                    />
                  )}
                  {item.replyPlan && item.replyPlan.channel !== 'other' && (
                    <ChannelBadge
                      channel={item.replyPlan.channel}
                      href={item.replyPlan.recipient.threadUrl || item.gmailUrl}
                    />
                  )}
                  {item.stage === 'send_resume' && (
                    <span className={`pkg-chip${item.packageReady ? ' ready' : ' missing'}`}>
                      {item.packageReady ? 'Package ready' : 'Package missing — generate first'}
                    </span>
                  )}
                  {item.followUpDue && (
                    <span className="pkg-chip missing">
                      Follow-up due ({item.waitingDays}d ≥ {item.followUpThresholdDays ?? 7}d)
                    </span>
                  )}
                  {item.theirReply && (
                    <span className="pkg-chip their-reply">Replied to you</span>
                  )}
                  {item.replyDue && (
                    <span className="pkg-chip reply-due">
                      Recruiter waiting on you
                      {item.unansweredDays != null ? ` · ${item.unansweredDays}d` : ''}
                    </span>
                  )}
                  {item.postDecline && (
                    <span className="pkg-chip declined">
                      Declined: {item.declineReasonLabel || 'skipped'}
                    </span>
                  )}
                  {item.postDecline && item.termsChanged && (
                    <span className="pkg-chip terms-changed">Terms may have changed</span>
                  )}
                  {item.afterSkip && (
                    <span className="pkg-chip declined">Skipped lead — new message</span>
                  )}
                  {item.lowMatch && <span className="pkg-chip missing">Low match</span>}
                  {item.resumeRequested && item.stage === 'decide_apply' && (
                    <span className="pkg-chip missing">Recruiter asked for résumé</span>
                  )}
                  {item.duplicateOfKey && onJumpToSurvivor && (
                    <a
                      className="link-button"
                      href={leadAnchorHref(item.duplicateOfKey)}
                      onClick={(e) => {
                        e.preventDefault()
                        onJumpToSurvivor(item.duplicateOfKey!)
                      }}
                    >
                      Duplicate of {item.duplicateOfTitle || 'this lead'}
                      {item.duplicateOfCompany ? ` @ ${item.duplicateOfCompany}` : ''}
                    </a>
                  )}
                </div>
              </div>
              <div className="next-action priority-wide">
                {showStatus ? (
                  <>
                    <p className="next-action-status">Current status: {panelStatus}</p>
                    {(replyInPanel || followupInPanel) && (
                      <p className="next-action-sendto">Send to: {sendTo}</p>
                    )}
                  </>
                ) : (
                  <p>{nextAction}</p>
                )}
              </div>
              <div className="priority-actions">
                {primaryButton}
                {item.company && item.title ? (
                  <HistoryLink company={item.company} title={item.title} normalizedKey={item.normalizedKey} />
                ) : (
                  <span className="btn disabled" title="History appears once this becomes a tracked lead">
                    History
                  </span>
                )}
                {item.applyUrl && !applyIsPrimary && (
                  <a className="btn" href={item.applyUrl} target="_blank" rel="noreferrer">
                    Job posting ↗
                  </a>
                )}
                {reopenUrl(item) && (
                  <a
                    className="btn"
                    href={reopenUrl(item)!}
                    title="Move this lead back to Pursued so it re-enters the normal flow"
                  >
                    Reopen
                  </a>
                )}
                {manageButton}
              </div>
              <div className="priority-meta priority-wide">
                {item.recruiterName && <span>{item.recruiterName}</span>}
                {item.recruiterPhone &&
                  (phoneHref ? (
                    <a className="phone-link" href={phoneHref} title="Call">
                      {item.recruiterPhone}
                    </a>
                  ) : (
                    <span>{item.recruiterPhone}</span>
                  ))}
                {item.replyPlan?.recipient.email && (
                  <span title={item.replyPlan.recipient.email}>Email · {item.replyPlan.recipient.email}</span>
                )}
                <span>
                  {item.contactAttempts
                    ? `${item.contactAttempts}× human contact · ${item.ageDays}d`
                    : `${item.ageDays}d`}
                  {item.waitingDays != null ? ` · waiting ${item.waitingDays}d` : ''}
                  {item.decidedAt ? ` · decided ${formatDecidedAt(item.decidedAt)}` : ''}
                  {item.commCount != null ? ` · ${item.commCount} messages` : ''}
                </span>
              </div>
            </div>

            {panelKind && item.normalizedKey && (
              <div className="lead-panel">
                {panelKind === 'manage' && (
                  <ManageLeadForm
                    normalizedKey={item.normalizedKey}
                    currentStatus={item.status}
                    initialStatus={
                      item.stage === 'send_resume' && item.draftReply
                        ? 'following_up:send_resume'
                        : item.stage === 'wait_schedule' && item.followUpDue
                          ? 'following_up'
                          : undefined
                    }
                    onApplied={(status) => onLeadActioned?.(item.id, CLOSING_STATUSES.has(status || ''))}
                    onCancel={() => setLeadPanel(null)}
                    message={messageTarget(item)}
                    senders={item.senders}
                    jdReview={item.jdReview}
                    packageSentHref={packageSentHref(item)}
                    onPackageSent={() => onLeadActioned?.(item.id, item.stage === 'send_resume')}
                    packageFolder={item.packageReady ? item.folderPath : undefined}
                    followupDraft={item.followupDraft}
                    followupOptions={[
                      ...(item.followupOptions || []),
                      // A Send résumé card's own note, when the pipeline sent no send_resume option.
                      ...(item.stage === 'send_resume' &&
                      item.draftReply &&
                      !(item.followupOptions || []).some((o) => o.kind === 'send_resume')
                        ? [{ kind: 'send_resume', label: 'send résumé', text: item.draftReply }]
                        : []),
                    ]}
                    reply={
                      replyInPanel
                        ? {
                            draft: item.draftReply || '',
                            original: item.messageBody,
                            from: item.recruiterName,
                            onSent: () => onLeadActioned?.(item.id, true),
                          }
                        : undefined
                    }
                    decline={
                      canDecline && item.declineGreeting
                        ? {
                            greeting: item.declineGreeting,
                            closing: declineClosing,
                            onClosed: () => onLeadActioned?.(item.id, true),
                          }
                        : undefined
                    }
                  />
                )}
              </div>
            )}

            {showDetail && item.stage === 'clarify' && (
              <div className="priority-detail">
                {item.messageBody?.trim() && (
                  <details className="original-message">
                    <summary>Original message from {item.recruiterName || 'recruiter'}</summary>
                    <pre className="draft original-message-body">{item.messageBody}</pre>
                  </details>
                )}
                {!item.draftReply && (
                  <p className="empty-hint">{NO_DRAFT_HINT}</p>
                )}
                <textarea
                  className="draft followup-edit"
                  rows={Math.max(6, draftOf(item).split('\n').length + 1)}
                  value={draftOf(item)}
                  onChange={(e) => setDrafts((d) => ({ ...d, [item.id]: e.target.value }))}
                  aria-label="Reply message (editable)"
                />
                <DetailMessageActions
                  item={item}
                  text={draftOf(item)}
                  onTextChange={(t) => setDrafts((d) => ({ ...d, [item.id]: t }))}
                  packageFolder={item.packageReady ? item.folderPath : undefined}
                  {...clarifySentProps(item, draftOf(item), {
                    recordable,
                    onReplyRecorded,
                    onReplySent,
                    onLeadActioned,
                    acknowledged: replyAcknowledged,
                    busy: replyScanning || replyRecording,
                    pageBusy: replyScanBusy,
                  })}
                />
                {!item.normalizedKey && item.messageId && declineReasons.length > 0 && (
                  <UnmatchedDecline
                    messageId={item.messageId}
                    channel={item.channel}
                    recruiterName={item.recruiterName}
                    company={item.company}
                    title={item.title}
                    reasons={declineReasons}
                    onClosed={() => onLeadActioned?.(item.id, true)}
                  />
                )}
                {dismissUrl(item) && (
                  <div className="actions secondary-actions">
                    <a
                      className="btn link muted"
                      href={dismissUrl(item)!}
                      onClick={() => onLeadActioned?.(item.id, true)}
                    >
                      Dismiss / marked replied
                    </a>
                  </div>
                )}
              </div>
            )}

            {showDetail && item.stage === 'send_resume' && (
              <div className="priority-detail send-steps">
                <ol className="step-list">
                  {!item.packageReady && (
                    <li>
                      <strong>Generate package</strong> — résumé + cover are not on disk yet
                      (Decide/apply or run <code>apply-package</code>). Folder currently has review
                      docs only.
                    </li>
                  )}
                  <li>
                    <strong>Open package folder</strong>{' '}
                    {item.folderPath ? (
                      <a className="btn link" href={revealFolderUrl(item.folderPath) || '#'}>
                        Open in Finder
                      </a>
                    ) : (
                      <span className="btn disabled">No folder path</span>
                    )}
                  </li>
                  <li>
                    <strong>Send the message</strong> to {item.recruiterName || 'recruiter'}
                    {item.recruiterEmail ? ` (${item.recruiterEmail})` : ''} — attach résumé + cover
                    letter, then click Message sent? and Package sent?
                    {!item.draftReply && <span className="empty-hint"> {NO_DRAFT_HINT}</span>}
                    <textarea
                      className="draft followup-edit"
                      rows={Math.max(6, draftOf(item).split('\n').length + 1)}
                      value={draftOf(item)}
                      onChange={(e) => setDrafts((d) => ({ ...d, [item.id]: e.target.value }))}
                      aria-label="Reply message (editable)"
                    />
                    <DetailMessageActions
                      item={item}
                      text={draftOf(item)}
                      onTextChange={(t) => setDrafts((d) => ({ ...d, [item.id]: t }))}
                      messageSentHref={
                        item.normalizedKey && draftOf(item).trim()
                          ? leadStatusUrl(item.normalizedKey, item.status || 'package_generated', '', {
                              channel: item.channel === 'linkedin' ? 'linkedin' : 'email',
                              message: draftOf(item),
                            })
                          : undefined
                      }
                      packageSentHref={packageSentHref(item)}
                      onPackageSent={() => onLeadActioned?.(item.id, true)}
                      packageFolder={item.packageReady ? item.folderPath : undefined}
                    />
                  </li>
                </ol>
              </div>
            )}

          </div>
          </li>
        )
        })}
      </ol>
      </div>
      )}
    </div>
  )
})
