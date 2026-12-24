/** Shared custom-URL helpers (Finder reveal, communications export) used by
 * both ArchivedLeadsPanel and DuplicateLeadsFolder — kept in one place so the
 * two never drift on how these links get built. */

// .ts extension: tests/test_page_person_email.py imports this file with plain Node.
import { addressName } from './greeting.ts'

/** Finder open of a company or role folder.
 * From HomeOffice: the mini1 File Sharing share, smb://mini1.local/Resumes/2026/<company>/<role>.
 * On mini1 itself Finder refuses to mount its own share ("There was a problem
 * connecting to the server"), so a browser on the server Mac gets the local
 * RevealFolder helper (tools/reveal-folder/) instead.
 * `folderPath` may be that relative path or an absolute path under Desktop/Resumes/2026. */
const SMB_FOLDER_BASE = 'smb://mini1.local/Resumes/2026'
const SMB_FOLDER_MARKER = '/Resumes/2026/'
const LOCAL_FOLDER_BASE = '~/Desktop/Resumes/2026'
const SERVER_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '[::1]', '::1'])

let clientOnServer: boolean | null = null
let serverListenAddress: string | null = null

/** Ask the Vite server whether this browser runs on the server Mac. Call before first render. */
export async function detectClientOnServer(): Promise<void> {
  try {
    const res = await fetch('/__client-on-server', { cache: 'no-store' })
    if (res.ok) {
      const body = await res.json()
      clientOnServer = Boolean(body.onServer)
      serverListenAddress = body.lanReachable === false ? String(body.listenAddress || '127.0.0.1') : null
    }
  } catch {
    // Fall back to the page hostname below.
  }
}

function onServerMac(): boolean {
  if (clientOnServer !== null) return clientOnServer
  return typeof window !== 'undefined' && SERVER_HOSTNAMES.has(window.location.hostname)
}

/** The loopback address the page server is bound to when other computers
 * can't reach it (null when reachable or unknown). */
export function serverLocalOnlyAddress(): string | null {
  return serverListenAddress
}

/** True when this browser is on the Mac that holds the résumé folders. */
export function isClientOnServer(): boolean {
  return onServerMac()
}

/** Open a custom-scheme or smb URL without navigating the page away. */
export function openLocalUrl(href: string): void {
  const frame = document.createElement('iframe')
  frame.style.display = 'none'
  frame.src = href
  document.body.appendChild(frame)
  window.setTimeout(() => frame.remove(), 5_000)
}

/** An smb:// folder URL as the link this browser can open (see revealFolderUrl). */
export function folderHref(smbUrl: string): string {
  if (!onServerMac() || !smbUrl.startsWith(SMB_FOLDER_BASE)) return smbUrl
  const rest = decodeURIComponent(smbUrl.slice(SMB_FOLDER_BASE.length))
  return `revealfolder://reveal?path=${encodeURIComponent(LOCAL_FOLDER_BASE + rest)}`
}

export function revealFolderUrl(folderPath?: string): string | null {
  if (!folderPath) return null
  const text = folderPath.trim()
  if (!text) return null
  if (text.startsWith('smb://')) return folderHref(text)
  let rest = text
  const markerAt = text.indexOf(SMB_FOLDER_MARKER)
  if (markerAt >= 0) {
    rest = text.slice(markerAt + SMB_FOLDER_MARKER.length)
  } else if (text.startsWith('/')) {
    return null
  }
  const segments = rest.split('/').filter(Boolean).map((part) => encodeURIComponent(part))
  if (!segments.length) return folderHref(SMB_FOLDER_BASE)
  return folderHref(`${SMB_FOLDER_BASE}/${segments.join('/')}`)
}

/** Export + open this lead's job_conversations ODT via the local API.
 * Cursor's embedded browser cannot launch viewcomms:// ("no application set"). */
/** `normalizedKey` is the lead's stored key. Send it when the card has it: a
 * lead first stored under a placeholder company or title keeps that key, so
 * the API cannot find it from today's company and title alone. */
export function viewCommunicationsUrl(
  company?: string,
  title?: string,
  normalizedKey?: string,
): string | null {
  if (!company?.trim() || !title?.trim()) return null
  const key = normalizedKey?.trim() ? `&key=${encodeURIComponent(normalizedKey.trim())}` : ''
  return `/api/view-comms?company=${encodeURIComponent(company)}&title=${encodeURIComponent(title)}${key}`
}

/**
 * The Gmail account-switcher slot (the "u/1" in https://mail.google.com/mail/u/1/...)
 * used for Gmail searches and the last-resort compose window. It is not the
 * Spexture mailbox, which is hosted outside Google.
 */
const RECRUITER_REPLY_ACCOUNT_SLOT = 1

/**
 * The recruiting-automation's tracked inbox (RECRUITING_GMAIL_USER in
 * reply_continuity.py). BCC'd on every recruiter-email send so the Sent-folder
 * scanner (comms_fast_cycle.py) can see this reply even though it's sent from
 * the Spexture account, not this inbox itself.
 */
const RECRUITER_REPLY_BCC = 'shawnbecker.recruiting@gmail.com'

/** The address every recruiter reply is sent from. */
export const SPEXTURE_FROM = 'shawn.becker@spexture.com'

export interface SentEmail {
  from: string
  to: string
  attached: string[]
  /** A copy was filed in the mailbox's Sent folder. */
  filed: boolean
  /** The message was logged on the lead. */
  logged: boolean
  logError?: string
  /** It went, with a problem worth knowing (the blind copy was refused, say). */
  warning?: string
}

/** Send a reply from the Spexture mailbox through mini1's API, which also logs it
 * (REQUIREMENTS ROUTE-9). `logHref` is the Message sent? helper URL for this message. */
export async function sendEmailFromPage(
  email: { to: string; subject: string },
  body: string,
  opts: { logHref?: string; attachFolder?: string } = {},
): Promise<SentEmail> {
  let log: Record<string, string> | undefined
  if (opts.logHref && isLoggedSendHref(opts.logHref)) {
    const url = new URL(opts.logHref)
    log = { scheme: url.protocol.replace(/:$/, '') }
    url.searchParams.forEach((value, key) => {
      log![key] = value
    })
  }
  let payload: Partial<SentEmail> & { ok?: boolean; error?: string } = {}
  let res: Response
  try {
    res = await fetch('/api/send-email', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ to: email.to, subject: email.subject, body, attach_folder: opts.attachFolder, log }),
    })
    payload = (await res.json()) as typeof payload
  } catch {
    // No usable answer: it may have gone before the connection dropped.
    throw new Error('No answer from mini1. Check the Spexture Sent folder before sending again.')
  }
  if (!res.ok || payload.ok === false) {
    throw new Error(payload.error || 'The message was not sent.')
  }
  return {
    from: payload.from || SPEXTURE_FROM,
    to: payload.to || email.to,
    attached: payload.attached || [],
    filed: Boolean(payload.filed),
    logged: Boolean(payload.logged),
    logError: payload.logError,
    warning: payload.warning,
  }
}

/** Gmail compose in the browser. Spexture mail is not a Google account, so this
 * window belongs to another address: the last resort, not the normal way to send. */
export function gmailComposeUrl(to: string, subject: string, body: string): string {
  const params = new URLSearchParams({
    view: 'cm',
    fs: '1',
    tf: '1',
    to,
    bcc: RECRUITER_REPLY_BCC,
    su: subject,
    body,
  })
  return `https://mail.google.com/mail/u/${RECRUITER_REPLY_ACCOUNT_SLOT}/?${params.toString()}`
}

/** Query string for the tools/<name>/ URL-scheme helpers. Not URLSearchParams:
 * its "+" for spaces survives Swift's URLComponents.queryItems as a literal
 * "+", so a normalized key like "acme::data engineer" would never match. */
export function helperQuery(params: Record<string, string | undefined>): string {
  return Object.entries(params)
    .filter(([, v]) => v != null && v !== '')
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v!)}`)
    .join('&')
}

const LOGGED_SEND_SCHEMES = new Set(['leadstatus:', 'recordreply:', 'declinelead:'])

/** True when this href is a Message sent? helper URL the page now posts to mini1. */
export function isLoggedSendHref(href: string): boolean {
  try {
    return LOGGED_SEND_SCHEMES.has(new URL(href).protocol)
  } catch {
    return false
  }
}

/** Log Message sent? on the machine serving the page. Vite on mini1 proxies this to its API. */
export async function postLoggedSend(href: string): Promise<void> {
  const url = new URL(href)
  const fields: Record<string, string> = { scheme: url.protocol.replace(/:$/, '') }
  url.searchParams.forEach((value, key) => {
    fields[key] = value
  })
  let payload: { ok?: boolean; error?: string } = {}
  let res: Response
  try {
    res = await fetch('/api/message-sent', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    })
    payload = (await res.json()) as { ok?: boolean; error?: string }
  } catch {
    throw new Error('Could not reach mini1 to log the message.')
  }
  if (!res.ok || payload.ok === false) {
    throw new Error(payload.error || 'Could not log the message on mini1.')
  }
}

/** Lead status change via tools/set-lead-status/ (`set-lead-status`). */
export function leadStatusUrl(
  key: string,
  status: string,
  reason: string,
  sent?: { channel: string; message: string },
): string {
  return `leadstatus://set?${helperQuery({
    key,
    status,
    reason: reason.trim(),
    sent_channel: sent?.channel,
    sent_message: sent?.message.trim(),
  })}`
}

/** Store pasted text on an inferred LinkedIn reply (REQUIREMENTS CONV-3). The same
 * logged-send post as Message sent?; the row gains its text and no new row is added. */
export function fillReplyUrl(key: string, conversationId: number, text: string): string {
  return `leadstatus://set?${helperQuery({
    key,
    fill_reply: String(conversationId),
    sent_message: text.trim(),
  })}`
}

/** Decline a lead via tools/decline-lead/ (`decline-lead`): skipped + reason, optional sent letter.
 * An unmatched pitch passes `messageId` instead of a lead key. The helper creates
 * the stub lead, then stores the reason. */
export function declineUrl(
  key: string,
  reason: string,
  note: string,
  opts: {
    channel?: string
    letter: boolean
    letterText?: string
    messageId?: string
    company?: string
    title?: string
    contactName?: string
  },
): string {
  return `declinelead://decline?${helperQuery({
    key: opts.messageId ? undefined : key,
    message_id: opts.messageId,
    reason,
    note: note.trim(),
    channel: opts.messageId ? opts.channel : opts.letter ? opts.channel : undefined,
    letter: opts.letter ? undefined : '0',
    letter_text: opts.letter ? opts.letterText?.trim() : undefined,
    company: opts.company,
    title: opts.title,
    contact_name: opts.contactName,
  })}`
}

/** Gmail search in the Spexture account — last resort when a lead has no thread or message link. */
export function gmailSearchUrl(query: string): string {
  return `https://mail.google.com/mail/u/${RECRUITER_REPLY_ACCOUNT_SLOT}/#search/${encodeURIComponent(query)}`
}

export interface SenderInfo {
  /** The recruiter's message — its signature often has email / phone / LinkedIn. */
  messageText?: string
  name?: string
  /** Real inbox only — LinkedIn relay addresses find nothing. */
  email?: string
  phone?: string
  company?: string
  title?: string
}

/** Drops placeholder company/title text ("Role TBD", "(end-client TBD)"). */
function cleanField(value: string | undefined): string {
  const v = (value || '')
    .replace(/\s*\([^)]*\b(?:tbd|unknown)\b[^)]*\)/gi, '')
    .trim()
  return /^(?:role\s+)?(?:tbd|unknown|n\/a)$/i.test(v) ? '' : v
}

const OWN_EMAIL_RE = /spexture\.com$|^shawnbecker\.recruiting@|^scbboston@|^sbecker@alum\.mit\.edu$/i
/** Same list as `_NOT_A_PERSON_RE` in pipeline/store.py (REQUIREMENTS ROUTE-5) —
 * role mailboxes, relays, job boards and ATS senders are never a send route. */
const NOT_A_PERSON_RE = new RegExp(
  '(?:^|[._-])(press|media|careers?|jobs?|hr|info|support|help|privacy|legal|accommodations?|' +
    'talent|recruiting|recruitment|hiring|apply|admin|contact|hello|sales|team|alerts?|' +
    'notifications?|updates|no-?reply|donotreply|mailer-daemon)@|' +
    'no[._-]?reply|marketing|@(?:[\\w-]+\\.)*linkedin\\.com$|@(alerts\\.)?talent\\.com$|@(mail\\.)?greenhouse(-mail)?\\.io$|' +
    '@ashbyhq\\.com$|@googlegroups\\.com$',
  'i',
)
const OWN_PHONE_DIGITS = '8578910896'

/** True for an address a person reads — not a role mailbox, relay, job board,
 * ATS sender, or Shawn's own. */
export function isPersonEmail(email: string): boolean {
  const e = email.trim().toLowerCase()
  return /^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$/.test(e) && !OWN_EMAIL_RE.test(e) && !NOT_A_PERSON_RE.test(e)
}

/** Email / phone / LinkedIn profile found in a recruiter's message (usually the
 * signature), skipping Shawn's own details and non-person addresses. */
export function extractSenderDetails(text: string): { email: string; phone: string; linkedin: string } {
  const email =
    (text.match(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g) || [])
      .map((e) => e.replace(/[.,;]+$/, ''))
      .find(isPersonEmail) || ''
  const phone =
    (text.match(/(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b/g) || []).find(
      (p) => !p.replace(/\D/g, '').endsWith(OWN_PHONE_DIGITS),
    ) || ''
  const linkedin = (text.match(/https?:\/\/(?:[a-z]{2,3}\.)?linkedin\.com\/in\/[\w%-]+\/?/i) || [''])[0]
  return { email: email.replace(/[.,;]+$/, ''), phone: phone.trim(), linkedin }
}

const quoted = (s: string) => `"${s}"`
const googleUrl = (q: string) => `https://www.google.com/search?q=${encodeURIComponent(q)}`

/** "Search for sender" links — one per kind of search the known fields support. */
export function senderSearchLinks(sender: SenderInfo): { label: string; href: string }[] {
  const name = (sender.name || '').trim()
  const email = (sender.email || '').trim()
  const phone = (sender.phone || '').trim()
  const company = cleanField(sender.company)
  const title = cleanField(sender.title)
  const links: { label: string; href: string }[] = []
  if (email) links.push({ label: `Gmail: ${email}`, href: gmailSearchUrl(email) })
  else if (name) links.push({ label: `Gmail: ${name}`, href: gmailSearchUrl(quoted(name)) })
  if (name) {
    links.push({
      label: 'LinkedIn: sender',
      href: `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(
        [name, company].filter(Boolean).join(' '),
      )}`,
    })
    links.push({ label: 'Web: sender', href: googleUrl([quoted(name), company].filter(Boolean).join(' ')) })
  }
  if (email) links.push({ label: 'Web: email', href: googleUrl(quoted(email)) })
  if (phone) links.push({ label: 'Web: phone', href: googleUrl(quoted(phone)) })
  if (company || title) {
    links.push({ label: 'Web: company + role', href: googleUrl([company, title, 'job'].filter(Boolean).join(' ')) })
    links.push({
      label: 'LinkedIn Jobs: role',
      href: `https://www.linkedin.com/jobs/search/?keywords=${encodeURIComponent(
        [title, company].filter(Boolean).join(' '),
      )}`,
    })
  }
  return links
}

/** One way to reach the recipient, as decided server-side (pipeline/reply_plan.py). */
export interface ReplyRoute {
  kind: 'compose' | 'thread' | 'profile' | 'notification' | 'gmail_thread' | 'company' | 'text' | 'call'
  channel: 'email' | 'linkedin' | 'other'
  to: string
  /** thread: the link is a LinkedIn conversation. */
  linkedin?: boolean
  /** company: the inbox's contact name, if saved. */
  name?: string
}

/** The card's reply plan (REQUIREMENTS ROUTE-1): the page renders it and never
 * re-derives channel, recipient or routes. */
export interface ReplyPlan {
  channel: 'linkedin' | 'email' | 'sms' | 'other'
  recipient: {
    name: string
    email: string
    phone: string
    threadUrl: string
    linkedinUrl: string
    via: string
  }
  subject: string
  hasRecruiter: boolean
  recruiterOwned: boolean
  routes: ReplyRoute[]
}

export const EMPTY_REPLY_PLAN: ReplyPlan = {
  channel: 'other',
  recipient: { name: '', email: '', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
  subject: '',
  hasRecruiter: false,
  recruiterOwned: false,
  routes: [],
}

/** How to reach the recruiter for a message sent from Manage Lead. */
export interface MessageTarget {
  plan: ReplyPlan
  /** What's known about the sender, for "Search for sender" and route labels. */
  sender: SenderInfo
}

export interface SendRoute {
  channel: 'email' | 'linkedin' | 'other'
  /** "Send message to Karth <k@ngt.com> for North Grand Technology — Data Engineer" */
  label: string
  /** Main button text — "Email Priyanshu", "Reply on LinkedIn", "Text Karth". */
  button: string
  /** How it's sent, for the Send to line: "email", "LinkedIn thread", "text". */
  how: string
  /** Address / number / link the message goes to (shown and copyable). */
  to: string
  /** Step 2 of the card: what happens on click and what's left to do. */
  step: string
  /** True: the link opens with the message filled in. False: copy it first, then paste. */
  prefilled: boolean
  /** A few words shown when the message cannot be filled in. */
  note?: string
  /** Email routes: the page can send this itself from the Spexture mailbox (ROUTE-9). */
  email?: { to: string; subject: string }
  /** True: the SendText helper confirms, sends and logs it — no Message sent click. */
  sendsAndLogs?: boolean
  href: (text: string) => string
}

function firstName(name: string): string {
  const n = name.trim()
  if (!n || n.includes('@')) return n
  return addressName(n)
}

/** Buttons and wording for the plan's routes, in the plan's order. */
export function sendRoutes(t: MessageTarget): SendRoute[] {
  const { plan } = t
  const name = (plan.recipient.name || t.sender.name || '').trim()
  const first = firstName(name)
  const company = cleanField(t.sender.company)
  const title = cleanField(t.sender.title)
  const forPart =
    company && title ? ` for ${company} — ${title}` : company ? ` for ${company}` : title ? ` for ${title}` : ''
  const who = name || 'the recruiter'
  return plan.routes.map((r): SendRoute => {
    const to = r.to
    switch (r.kind) {
      case 'compose': {
        const button = `Email ${first || to}`
        return {
          channel: 'email',
          label: `Send message to ${name && name.toLowerCase() !== to.toLowerCase() ? `${name} <${to}>` : to}${forPart}`,
          button,
          how: 'email',
          to,
          step: `Click "${button}", check the recipient, then press Send now. It goes out from ${SPEXTURE_FROM}.`,
          prefilled: true,
          email: { to, subject: plan.subject },
          href: (text) => gmailComposeUrl(to, plan.subject, text),
        }
      }
      case 'thread': {
        const button = r.linkedin ? 'Reply on LinkedIn' : 'Reply in the thread'
        return {
          channel: r.channel,
          label: `Send message in the ${r.linkedin ? 'LinkedIn ' : ''}thread with ${who}${forPart}`,
          button,
          how: r.linkedin ? 'LinkedIn thread' : 'thread',
          to,
          step: `Click "${button}". The thread opens and the message is copied. Paste it and press Send.`,
          prefilled: false,
          note: r.linkedin ? 'Paste into the thread.' : undefined,
          href: () => to,
        }
      }
      case 'profile': {
        const button = `Message ${first || 'them'} on LinkedIn`
        return {
          channel: 'linkedin',
          label: `Send message to ${who} on LinkedIn${forPart}`,
          button,
          how: 'LinkedIn profile',
          to,
          step: `Click "${button}". Their profile opens and the message is copied. Click Message, paste it and press Send.`,
          prefilled: false,
          href: () => to,
        }
      }
      case 'notification': {
        const button = 'Open LinkedIn notification'
        return {
          channel: 'linkedin',
          label: `Answer ${who} on LinkedIn${forPart}`,
          button,
          how: 'LinkedIn (via the notification email)',
          to,
          step: `Click "${button}". LinkedIn's email opens and the message is copied. Click its Reply button to open the LinkedIn conversation, paste it and press Send.`,
          prefilled: false,
          href: () => to,
        }
      }
      case 'gmail_thread': {
        const button = 'Reply in Gmail'
        return {
          channel: 'email',
          label: `Reply in the email thread with ${who}${forPart}`,
          button,
          how: 'email thread',
          to,
          step: `Click "${button}". The email thread opens and the message is copied. Click Reply, paste it and press Send.`,
          prefilled: false,
          href: () => to,
        }
      }
      case 'company': {
        const org = (r.name || company || to).trim()
        const button = `Email ${company || to}`
        return {
          channel: 'email',
          label: `Send message to ${org} <${to}> about ${title || 'the role'}`,
          button,
          how: 'email',
          to,
          step: `Click "${button}", check the recipient, then press Send now. It goes out from ${SPEXTURE_FROM}.`,
          prefilled: true,
          email: { to, subject: plan.subject },
          href: (text) => gmailComposeUrl(to, plan.subject, text),
        }
      }
      case 'text': {
        const button = `Text ${first || to}`
        return {
          channel: 'other',
          label: `Text ${who} at ${to}${forPart}`,
          button,
          how: 'text',
          to,
          step: `Click "${button}". Check the message in the window that opens and click Send — it goes out from Messages and is logged on the lead.`,
          prefilled: true,
          sendsAndLogs: true,
          href: () => smsUrl(to),
        }
      }
      case 'call': {
        const button = `Call ${first || to}`
        return {
          channel: 'other',
          label: `Call ${who} at ${to} (office line — not textable)${forPart}`,
          button,
          how: 'call',
          to,
          step: `Click "${button}" and use the message as talking points.`,
          prefilled: false,
          href: () => callUrl(to),
        }
      }
    }
  })
}

/** SendText helper: confirm window → Messages → logged via set-lead-status (or decline-lead). */
export function sendTextUrl(
  key: string,
  to: string,
  name: string,
  message: string,
  after: { status: string } | { declineReason: string; declineNote?: string },
): string {
  const q: Record<string, string> = { key, to, name, message }
  if ('status' in after) q.status = after.status
  else {
    q.decline_reason = after.declineReason
    if (after.declineNote) q.decline_note = after.declineNote
  }
  return `sendtext://send?${helperQuery(q)}`
}

/** RecordReply helper: confirm the reply sent on LinkedIn → record-unmatched-reply. */
export const recordReplyUrl = (messageId: string, name: string, text: string, channel = 'linkedin') =>
  `recordreply://record?${helperQuery({ message_id: messageId, name, text, channel })}`

export const smsUrl = (phone: string) => `sms:${phone.replace(/[^\d+]/g, '')}`
export const callUrl = (phone: string) => `tel:${phone.replace(/[^\d+]/g, '')}`

/** Step 2 when no route was found — the Send to box in Manage lead has everything to copy. */
export const NO_ROUTE_STEP =
  'No email, LinkedIn or phone found. Copy the Send to details and the message from Manage lead into your email or LinkedIn, then press Send.'

/** Save a contact found via Search for sender (set-lead-status --contact-*). */
export function saveContactUrl(
  key: string,
  c: { name: string; email: string; phone: string; linkedin: string; role: string },
): string {
  return `leadstatus://set?${helperQuery({
    key,
    contact_name: c.name.trim(),
    contact_email: c.email.trim(),
    contact_phone: c.phone.trim(),
    contact_linkedin: c.linkedin.trim(),
    contact_role: c.role,
  })}`
}

export function formatDecidedAt(iso?: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10) || '—'
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
}

/** Real HTML id for a lead's row, used as a genuine `<a href="#...">`
 * anchor target — every row that can be jumped to (Contact priority,
 * Decide/apply, Archived, and each duplicate row on the Duplicates skipped
 * tab) gets one, via this single shared function, so an href built on one
 * side always matches the id rendered on the other. normalizedKeys look
 * like "company::title", not valid as a raw HTML id, so non-id-safe
 * characters are collapsed to `-`. */
export function leadAnchorId(normalizedKey: string): string {
  return `lead-${normalizedKey.replace(/[^a-zA-Z0-9_-]/g, '-')}`
}

/** `href` for a real anchor link to a lead's row — combine with an onClick
 * that does the actual tab-switch (see App.tsx's onViewDuplicates /
 * onJumpToSurvivor) since the target only exists in the DOM once the
 * right tab is showing; the plain hash href still makes the link a real,
 * inspectable, right-click-able anchor rather than a JS-only button. */
export function leadAnchorHref(normalizedKey: string): string {
  return `#${leadAnchorId(normalizedKey)}`
}

/** Scrolls to and briefly flashes the row for `normalizedKey` — used after
 * switching tabs, or opening the Archived <details> (see App.tsx's
 * onJumpToSurvivor/onViewDuplicates) to land on a lead that's now visible.
 *
 * 2026-08-17: an earlier version of duplicate-lead navigation tried to
 * reach into a *closed* `<details>` element via `scrollIntoView` — that
 * doesn't reliably work (closed <details> content has no layout box until
 * opened, and browsers differ on auto-expanding for fragment navigation).
 * The fix was architectural for the Duplicates-skipped case ("Duplicates
 * skipped" became its own top-level tab instead of a nested folder), but
 * the *target* can still be the "Archived / decided leads" <details> below
 * the tabs (a survivor jump can land there — see locateLeadTab's 'archived'
 * branch), and *that* re-render can take more than one frame to settle:
 * opening it + ArchivedLeadsPanel's own filter-reset effect are two
 * separate state updates, not one. A fixed double-rAF can fire in the gap
 * between them and find a not-yet-laid-out (zero-size) element and
 * silently no-op. Polling for an actually-laid-out element (non-empty
 * getClientRects) up to ~20 frames (~one-third of a second) instead of
 * guessing exactly how many re-renders are involved fixes that without the
 * caller needing to know that stage-and-filter-reset happens at all.
 *
 * 2026-08-18: switched `behavior: 'smooth'` → `'auto'` (instant) after
 * confirming the *actual* bug behind "the Duplicate of link does nothing"
 * — with 1200+ archived rows, the target can be tens of thousands of
 * pixels down the page, and a smooth scroll across that distance took
 * ~2.2s in testing. The `.lead-highlight` flash (App.css) only lasts 2.5s
 * *from click time*, before the scroll even starts — so by the time the
 * page finished crawling down, the highlight had already faded (or was
 * about to), leaving the user staring at an unmarked row indistinguishable
 * from 1000+ others. It scrolled, technically, but looked completely
 * broken. Jumping instantly removes that race entirely regardless of list
 * size or which browser's smooth-scroll timing is in play. Also updates
 * the URL hash (via replaceState, not a real navigation) once landed, so
 * the address bar gives visible confirmation the click did something —
 * restores the "real, inspectable anchor" behavior `leadAnchorHref` was
 * meant to have (bookmarkable, right-click-able) instead of a silently
 * JS-only jump.
 *
 * 2026-08-18 (later same day): the 20-frame (~330ms) polling budget above
 * turned out to be too short for the "survivor already fully decided, so
 * open the 1200+-row Archived panel" path — confirmed live: highlightKey
 * was correctly set (visible as the flashed row once you scrolled/zoomed
 * out to find it yourself) but the *actual* scroll never fired, because
 * that panel's <details> opening plus its own filter-reset re-render of
 * every archived row settled in ~650ms — comfortably past 20 frames'
 * worth of polling, so `tryScroll` silently exhausted its attempts and
 * gave up just short of the row being ready. Switched to a wall-clock
 * deadline (2s) instead of a fixed frame count — rAF cadence isn't
 * guaranteed to be ~16ms (a backgrounded/throttled tab can be much
 * slower), so counting frames was measuring the wrong thing regardless of
 * how many were allowed. */
export function scrollToLeadRow(normalizedKey: string): void {
  const id = leadAnchorId(normalizedKey)
  const deadline = performance.now() + 2_000
  const tryScroll = () => {
    const el = document.getElementById(id)
    if (el && el.getClientRects().length > 0) {
      el.scrollIntoView({ behavior: 'auto', block: 'center' })
      if (window.location.hash !== `#${id}`) {
        window.history.replaceState(null, '', `#${id}`)
      }
      return
    }
    if (performance.now() < deadline) requestAnimationFrame(tryScroll)
  }
  requestAnimationFrame(tryScroll)
}
