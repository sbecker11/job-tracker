import { useState } from 'react'
import { ChannelBadge } from './ChannelBadge'
import { LEAD_STATUS_OPTIONS, ManageLeadForm } from './ManageLeadStatus'
import { EMPTY_REPLY_PLAN, fillReplyUrl, postLoggedSend } from '../lib/links'
import { formatMessageTime, isSkippedThread, type OpenThread, type ThreadMessage } from '../lib/conversations'

function statusLabel(status: string): string {
  return LEAD_STATUS_OPTIONS.find((o) => o.value === status)?.label || status
}

/** A LinkedIn reply the pipeline only inferred (TURN-6): shown where it was
 * sent, with a box to paste the text. Saving fills that same row (CONV-3). */
function InferredReplyGap({
  normalizedKey,
  message,
  onSaved,
  save,
}: {
  normalizedKey: string
  message: ThreadMessage
  onSaved: () => void
  save: (href: string) => Promise<void>
}) {
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const onSave = () => {
    if (saving || !text.trim()) return
    setSaving(true)
    setError('')
    void save(fillReplyUrl(normalizedKey, message.id, text))
      .then(onSaved)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Could not save the text.'))
      .finally(() => setSaving(false))
  }
  return (
    <div className="thread-gap">
      <p className="thread-gap-text">You replied on LinkedIn; text not recorded.</p>
      {!open ? (
        <button type="button" className="btn link" onClick={() => setOpen(true)}>
          Paste the text
        </button>
      ) : (
        <>
          <textarea
            className="draft followup-edit"
            rows={5}
            value={text}
            placeholder="Copy your message from the LinkedIn conversation and paste it here"
            aria-label="Text of the reply you sent on LinkedIn"
            onChange={(e) => setText(e.target.value)}
          />
          <div className="actions">
            <button type="button" className="btn primary" disabled={saving || !text.trim()} onClick={onSave}>
              {saving ? 'Saving…' : 'Save text'}
            </button>
            <button type="button" className="btn link muted" onClick={() => setOpen(false)}>
              Cancel
            </button>
          </div>
        </>
      )}
      {error && (
        <p className="quality-review" role="status">
          {error}
        </p>
      )}
    </div>
  )
}

function Message({
  normalizedKey,
  message,
  onChanged,
  save,
}: {
  normalizedKey: string
  message: ThreadMessage
  onChanged: () => void
  save: (href: string) => Promise<void>
}) {
  const side = message.direction === 'note' || message.automated ? 'note' : message.direction
  const who =
    message.direction === 'note' ? 'Note' : message.automated ? 'Automated mail' : message.from || 'Recruiter'
  const text = message.body.trim() || message.summary.trim()
  return (
    <li className={`thread-message ${side}`}>
      <div className="thread-message-head">
        <span className="thread-message-from">{who}</span>
        <time dateTime={message.at}>{formatMessageTime(message.at)}</time>
        {message.direction !== 'note' && <ChannelBadge channel={message.channel} />}
      </div>
      {message.textMissing ? (
        <InferredReplyGap normalizedKey={normalizedKey} message={message} onSaved={onChanged} save={save} />
      ) : (
        <pre className="draft thread-message-body">{text || '(no text recorded)'}</pre>
      )}
    </li>
  )
}

interface Props extends OpenThread {
  /** The lead's card draft, when a card on the page already has one for this reply. */
  cardDraft?: string
  /** Something was logged or changed: read the thread again. */
  onChanged: () => void
  /** Posts a logged-send link to the local API (tests pass a stub). */
  save?: (href: string) => Promise<void>
}

/** One conversation, both sides, oldest to newest, with the Manage lead form
 * under it: the same editable message and CARD-15 button row every card uses,
 * so Message sent? logs the exact text through the logged-send path (LOG-1). */
export function ConversationThread({ thread, compose, cardDraft, onChanged, save = postLoggedSend }: Props) {
  const plan = compose.replyPlan ?? EMPTY_REPLY_PLAN
  const threadLink = plan.recipient.threadUrl || undefined
  const first = !thread.messages.some((m) => m.direction !== 'note' && !m.automated)
  // The form starts over after each send. New mail arriving while Shawn types
  // does not reset it, so the key is the send count and not the message count.
  const [sentCount, setSentCount] = useState(0)
  const onSent = () => {
    setSentCount((n) => n + 1)
    onChanged()
  }
  return (
    <section className="thread-panel" aria-label="Conversation">
      <header className="thread-head">
        <div>
          <h3>
            {thread.company} <span className="thread-title">— {thread.title}</span>
          </h3>
          <p className="meta">
            {thread.contactName || 'No contact name on file'} · {statusLabel(thread.status)}
          </p>
        </div>
        <div className="badges">
          {thread.unanswered && <span className="pkg-chip reply-due">Unanswered</span>}
          {isSkippedThread(thread) && <span className="pkg-chip missing">Skipped lead</span>}
          <ChannelBadge channel={thread.channel} href={threadLink} />
        </div>
      </header>

      {thread.messages.length ? (
        <ol className="thread-messages">
          {thread.messages.map((m) => (
            <Message key={m.id} normalizedKey={thread.normalizedKey} message={m} onChanged={onChanged} save={save} />
          ))}
        </ol>
      ) : (
        <p className="empty-hint">Nothing has been said on this lead yet. Write the first message below.</p>
      )}

      <div className="lead-panel thread-compose">
        <ManageLeadForm
          key={`${thread.normalizedKey}:${sentCount}`}
          normalizedKey={thread.normalizedKey}
          currentStatus={thread.status}
          inThread
          jdReview={compose.jdReview}
          onApplied={onChanged}
          message={{
            plan,
            sender: {
              name: plan.recipient.name || thread.contactName,
              email: plan.recipient.email,
              phone: plan.recipient.phone,
              company: thread.company,
              title: thread.title,
              messageText: compose.theirMessage,
            },
          }}
          reply={{
            draft: (sentCount === 0 && cardDraft) || compose.draft || '',
            original: compose.theirMessage,
            from: thread.contactName,
            onSent,
            firstMessage: first,
          }}
        />
      </div>
    </section>
  )
}
