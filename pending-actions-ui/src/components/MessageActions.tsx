import { useEffect, useRef, useState } from 'react'
import { copyMessageText, sameMessage, textFromCopyTarget } from '../lib/copyMessage'
import {
  isClientOnServer,
  isLoggedSendHref,
  openLocalUrl,
  postLoggedSend,
  revealFolderUrl,
  sendEmailFromPage,
  SPEXTURE_FROM,
  type SendRoute,
} from '../lib/links'
import { checkMessage, type QualityContext, type QualityIssue } from '../lib/replyQuality'

/** The one button row under every editable message, in the order of the task:
 * Copy message → Send message → Message sent? → Package sent? (when a package is ready). */
export interface MessageActionsProps {
  text: string
  /** "Apply fix" in the quality check writes the fixed text back. */
  onTextChange?: (text: string) => void
  quality: QualityContext
  route?: SendRoute
  /** Used instead of route.href when the route sends and logs itself (SendText). */
  selfLogHref?: string
  /** Logs the exact text; omit when onMessageSent does the logging (e.g. a Sent scan). */
  messageSentHref?: string
  onMessageSent?: () => void
  /** Already logged elsewhere (e.g. an earlier Sent scan for this inbound). */
  messageSentDone?: boolean
  messageSentBusy?: boolean
  /** mps://mark — shown only when the lead's résumé package is ready and not yet marked sent. */
  packageSentHref?: string
  onPackageSent?: () => void
  /** Role folder that holds the résumé and cover letter, when the package is on disk. */
  packageFolder?: string
  onSendOpened?: () => void
}

function timeNow(): string {
  return new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
}

async function showPackageFolder(folder: string): Promise<string> {
  if (isClientOnServer()) {
    try {
      const res = await fetch('/api/reveal-package', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder }),
      })
      const body = (await res.json()) as { ok?: boolean; files?: string[] }
      if (res.ok && body.files?.length) return 'Finder is showing the résumé and cover letter. Drag them onto the LinkedIn message.'
      if (res.ok) return 'Opened the lead folder. The résumé and cover letter are not both in it yet.'
    } catch {
      /* fall through to the folder link */
    }
  }
  const href = revealFolderUrl(folder)
  if (!href) return 'Could not open the lead folder.'
  openLocalUrl(href)
  return 'Opened the lead folder.'
}

export function MessageActions({
  text,
  onTextChange,
  quality,
  route,
  selfLogHref,
  messageSentHref,
  onMessageSent,
  messageSentDone = false,
  messageSentBusy = false,
  packageSentHref,
  onPackageSent,
  packageFolder,
  onSendOpened,
}: MessageActionsProps) {
  const [copiedText, setCopiedText] = useState<string | null>(null)
  const [copyFailed, setCopyFailed] = useState(false)
  const copiedByEvent = useRef(false)
  const copiedOnPointer = useRef(false)
  const loggingRef = useRef(false)
  const [review, setReview] = useState<QualityIssue[] | null>(null)
  const [sentAt, setSentAt] = useState('')
  const [logging, setLogging] = useState(false)
  const [logError, setLogError] = useState('')
  const [packageAt, setPackageAt] = useState('')
  const [packageNote, setPackageNote] = useState('')
  // The text the confirm step was opened for: an edit closes it, so nothing
  // goes out that the quality check has not seen.
  const [confirmFor, setConfirmFor] = useState<string | null>(null)
  // Sent from the page, whether or not it could be logged: never send it twice.
  const [emailed, setEmailed] = useState(false)
  const sendingRef = useRef(false)
  const [attach, setAttach] = useState(false)
  const [sending, setSending] = useState(false)
  const [sendError, setSendError] = useState('')
  const [sendNote, setSendNote] = useState('')
  const hasText = Boolean(text.trim())
  const copied = hasText && copiedText === text
  const messageSent = messageSentDone || Boolean(sentAt)

  useEffect(() => {
    const mark = () => {
      copiedByEvent.current = true
      setCopyFailed(false)
      setCopiedText(text)
    }
    const onCopy = (e: ClipboardEvent) => {
      const got = textFromCopyTarget(e.target) || textFromCopyTarget(document.activeElement)
      if (sameMessage(got, text)) mark()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key.toLowerCase() !== 'c' || e.altKey || e.shiftKey || e.metaKey || !e.ctrlKey) return
      if (!sameMessage(textFromCopyTarget(document.activeElement), text)) return
      let ok = false
      try {
        ok = document.execCommand('copy')
      } catch {
        ok = false
      }
      if (ok) mark()
    }
    document.addEventListener('copy', onCopy, true)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('copy', onCopy, true)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [text])

  const doCopy = (body: string, anchor: HTMLElement) => {
    const ok = copyMessageText(body, anchor)
    if (ok || copiedByEvent.current) {
      copiedByEvent.current = false
      setCopyFailed(false)
      setCopiedText(body)
      return
    }
    setCopyFailed(true)
  }
  const checkThenCopy = (anchor: HTMLElement) => {
    const issues = checkMessage(text, quality)
    setReview(issues)
    if (!issues.length) doCopy(text, anchor)
  }
  /** Send message before Copy message (2027-01-01): run the same quality
   * check and copy first. True when the message is checked and on the
   * clipboard, so the send can go ahead; false leaves the review showing. */
  const copyForSend = (anchor: HTMLElement): boolean => {
    if (copied) return true
    const issues = checkMessage(text, quality)
    setReview(issues)
    if (issues.length) return false
    const ok = copyMessageText(text, anchor)
    if (ok || copiedByEvent.current) {
      copiedByEvent.current = false
      setCopyFailed(false)
      setCopiedText(text)
      return true
    }
    setCopyFailed(true)
    return false
  }
  const copyOnPointerDown = (anchor: HTMLElement, run: (anchor: HTMLElement) => void) => {
    copiedOnPointer.current = true
    run(anchor)
  }
  const copyOnClick = (anchor: HTMLElement, run: (anchor: HTMLElement) => void) => {
    if (copiedOnPointer.current) {
      copiedOnPointer.current = false
      return
    }
    run(anchor)
  }
  const applyFix = (issue: QualityIssue) => {
    if (!issue.fix || !onTextChange) return
    const next = issue.fix(text)
    onTextChange(next)
    setReview(checkMessage(next, quality))
  }
  const logMessage = () => {
    setSentAt(timeNow())
    onMessageSent?.()
  }
  const onMessageSentClick = (event: { preventDefault: () => void }) => {
    if (loggingRef.current || messageSent || messageSentBusy) return
    if (!messageSentHref || !isLoggedSendHref(messageSentHref)) {
      logMessage()
      return
    }
    event.preventDefault()
    loggingRef.current = true
    setLogging(true)
    setLogError('')
    void postLoggedSend(messageSentHref)
      .then(() => logMessage())
      .catch((err: unknown) => {
        setLogError(err instanceof Error ? err.message : 'Could not log the message on mini1.')
      })
      .finally(() => {
        loggingRef.current = false
        setLogging(false)
      })
  }

  // Every email route goes out from the page itself, from the Spexture mailbox,
  // after a confirm step (REQUIREMENTS ROUTE-9). Nothing opens a Gmail window.
  // A card not yet on a lead has no Message sent? link: it is sent, not logged.
  const direct = route?.email
  const canLog = Boolean(messageSentHref && isLoggedSendHref(messageSentHref))
  const mentionsAttachment = /\battach/i.test(text)
  const openConfirm = () => {
    setAttach(Boolean(packageFolder) && mentionsAttachment)
    setSendError('')
    setConfirmFor(text)
  }
  const confirming = confirmFor === text && !emailed
  const sendNow = () => {
    if (!direct || !confirming || sendingRef.current) return
    sendingRef.current = true
    setSending(true)
    setSendError('')
    void sendEmailFromPage(direct, text, {
      logHref: canLog ? messageSentHref : undefined,
      attachFolder: attach ? packageFolder : undefined,
    })
      .then((sent) => {
        const parts = [`Sent to ${sent.to} from ${sent.from}`]
        if (sent.attached.length) parts.push(`with ${sent.attached.join(' and ')}`)
        let note = `${parts.join(' ')}.`
        if (!canLog) note += ' This message is not on a lead yet, so it was not logged.'
        else if (!sent.logged) note += ` It was not logged on the lead${sent.logError ? `: ${sent.logError}` : '.'}`
        if (!sent.filed) note += ' No copy was filed in the Sent folder.'
        if (sent.warning) note += ` ${sent.warning}`
        if (canLog && !sent.logged) note += ' Click "Message sent?" to log it.'
        setSendNote(note)
        setConfirmFor(null)
        setEmailed(true)
        // Not logged: the card stays as it is, with Message sent? to log it by hand.
        if (sent.logged) logMessage()
      })
      .catch((err: unknown) => {
        setSendError(err instanceof Error ? err.message : 'The message was not sent.')
      })
      .finally(() => {
        sendingRef.current = false
        setSending(false)
      })
  }

  const sendHref = route ? (route.sendsAndLogs ? selfLogHref || '' : route.href(text)) : ''
  const messageSentLabel = messageSentBusy || logging ? 'Logging…' : messageSent ? 'Message sent ✓' : 'Message sent?'

  return (
    <div className="message-actions">
      <div className="actions">
        <button
          type="button"
          className={copied ? 'btn' : 'btn primary'}
          disabled={!hasText}
          title="Selects this reply and copies it, the same way as Copy on the selection"
          onMouseDown={(e) => {
            e.preventDefault()
            copyOnPointerDown(e.currentTarget, checkThenCopy)
          }}
          onClick={(e) => copyOnClick(e.currentTarget, checkThenCopy)}
        >
          {copied ? 'Copied ✓' : 'Copy message'}
        </button>
        {direct ? (
          hasText && !messageSent && !emailed ? (
            <button
              type="button"
              className="btn"
              onClick={(e) => {
                if (copyForSend(e.currentTarget)) openConfirm()
              }}
              title={route?.step}
            >
              Send message
            </button>
          ) : (
            <span className="btn disabled" title={messageSent || emailed ? 'Already sent' : 'Write the message first'}>
              Send message
            </span>
          )
        ) : route && sendHref && hasText ? (
          <a
            className="btn"
            href={sendHref}
            target={route.sendsAndLogs ? undefined : '_blank'}
            rel="noreferrer"
            title={route.step}
            onClick={(e) => {
              // Checks and copies the message first, so one click is enough;
              // with a suggestion showing, nothing opens.
              if (!copyForSend(e.currentTarget)) {
                e.preventDefault()
                return
              }
              if (route.sendsAndLogs) logMessage()
              else onSendOpened?.()
            }}
          >
            Send message
          </a>
        ) : (
          <span
            className="btn disabled"
            title={
              !route
                ? 'No email, LinkedIn or phone found'
                : hasText
                  ? `No send link for ${route.how} here; send it yourself, then click Message sent?`
                  : 'Write the message first'
            }
          >
            Send message
          </span>
        )}
        {messageSentHref ? (
          <button
            type="button"
            className={messageSent ? 'btn muted' : 'btn'}
            disabled={logging || messageSent || messageSentBusy}
            onClick={onMessageSentClick}
            title="After you send it: log the message and start the wait clock"
          >
            {messageSentLabel}
          </button>
        ) : (
          <button
            type="button"
            className={messageSent ? 'btn muted' : 'btn'}
            disabled={!onMessageSent || messageSent || messageSentBusy}
            onClick={logMessage}
            title="After you send it: log the message and start the wait clock"
          >
            {messageSentLabel}
          </button>
        )}
        {packageFolder && (
          <button
            type="button"
            className="btn"
            onClick={() => void showPackageFolder(packageFolder).then(setPackageNote)}
            title="Opens Finder with this lead's résumé and cover letter selected"
          >
            Show résumé &amp; cover letter
          </button>
        )}
        {packageSentHref && (
          <a
            className={packageAt ? 'btn muted' : 'btn'}
            href={packageSentHref}
            onClick={() => {
              setPackageAt(timeNow())
              onPackageSent?.()
            }}
            title="After the résumé (and cover letter) went out with the message: mark the package sent"
          >
            {packageAt ? 'Package sent ✓' : 'Package sent?'}
          </a>
        )}
        {route && (
          <span className="send-how">
            {direct
              ? `sends from ${SPEXTURE_FROM}`
              : (route.note ?? (route.prefilled ? `opens ${route.how}, filled in` : `opens ${route.how}`))}
          </span>
        )}
      </div>
      {direct && confirming && !messageSent && (
        <div className="send-confirm" role="group" aria-label="Confirm send">
          <p>
            Send this message to <strong>{direct.to}</strong> from <strong>{SPEXTURE_FROM}</strong>? Subject:{' '}
            {direct.subject}
          </p>
          {packageFolder && (
            <label className="send-attach">
              <input type="checkbox" checked={attach} onChange={(e) => setAttach(e.target.checked)} /> Attach the résumé
              and cover letter
            </label>
          )}
          {mentionsAttachment && !attach && (
            <p className="quality-review" role="status">
              The message mentions an attachment, and nothing will be attached.
            </p>
          )}
          {sendError && (
            <p className="quality-review" role="status">
              {sendError}
            </p>
          )}
          <div className="actions">
            <button type="button" className="btn primary" disabled={sending} onClick={sendNow}>
              {sending ? 'Sending…' : 'Send now'}
            </button>
            <button type="button" className="btn link muted" disabled={sending} onClick={() => setConfirmFor(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}
      {sendNote && (
        <p className={emailed && !messageSent ? 'quality-review' : 'quality-ok'} role="status">
          {sendNote}
        </p>
      )}
      {review && review.length === 0 && copied && <p className="quality-ok">Quality check passed ✓ — copied.</p>}
      {copyFailed && !copied && (
        <p className="quality-review" role="status">
          The reply is selected. Right-click Copy, or press Command+C or Control+C. Send message turns on once that copy happens.
        </p>
      )}
      {packageNote && <p className="quality-ok">{packageNote}</p>}
      {review && review.length > 0 && (
        <div className="quality-review" role="status">
          <p className="quality-title">
            Quality check — {review.length} {review.length === 1 ? 'suggestion' : 'suggestions'} before you copy
          </p>
          <ul>
            {review.map((i) => (
              <li key={i.id} className={`quality-item ${i.level}`}>
                <span className="quality-level">{i.level === 'rule' ? 'House rule' : 'Suggestion'}</span>{' '}
                {i.message} <span className="quality-suggestion">{i.suggestion}</span>
                {i.fix && onTextChange && (
                  <button type="button" className="btn link" onClick={() => applyFix(i)}>
                    Apply fix
                  </button>
                )}
              </li>
            ))}
          </ul>
          <div className="actions">
            <button
              type="button"
              className="btn primary"
              onMouseDown={(e) => {
                e.preventDefault()
                copyOnPointerDown(e.currentTarget, checkThenCopy)
              }}
              onClick={(e) => copyOnClick(e.currentTarget, checkThenCopy)}
            >
              Check again &amp; copy
            </button>
            <button
              type="button"
              className={copied ? 'btn muted' : 'btn'}
              onMouseDown={(e) => {
                e.preventDefault()
                copyOnPointerDown(e.currentTarget, doCopy.bind(null, text))
              }}
              onClick={(e) => copyOnClick(e.currentTarget, doCopy.bind(null, text))}
            >
              {copied ? 'Copied anyway ✓' : 'Copy anyway'}
            </button>
          </div>
        </div>
      )}
      {logError && (
        <p className="quality-review" role="status">
          {logError}
        </p>
      )}
      {(sentAt || packageAt) && (
        <p className="send-status ok">
          {sentAt ? `Message sent ✓ — logged at ${sentAt}.` : ''}
          {sentAt && packageAt ? ' ' : ''}
          {packageAt ? `Package sent ✓ — marked at ${packageAt}.` : ''}
        </p>
      )}
    </div>
  )
}
