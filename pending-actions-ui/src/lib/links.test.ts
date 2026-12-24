import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  EMPTY_REPLY_PLAN,
  NO_ROUTE_STEP,
  callUrl,
  declineUrl,
  extractSenderDetails,
  fillReplyUrl,
  folderHref,
  formatDecidedAt,
  gmailComposeUrl,
  gmailSearchUrl,
  helperQuery,
  isClientOnServer,
  isLoggedSendHref,
  isPersonEmail,
  leadAnchorHref,
  leadAnchorId,
  leadStatusUrl,
  openLocalUrl,
  postLoggedSend,
  sendEmailFromPage,
  recordReplyUrl,
  revealFolderUrl,
  saveContactUrl,
  scrollToLeadRow,
  sendRoutes,
  sendTextUrl,
  senderSearchLinks,
  smsUrl,
  viewCommunicationsUrl,
  type ReplyPlan,
  type ReplyRoute,
} from './links'

function setPageUrl(url: string) {
  ;(window as unknown as { happyDOM: { setURL: (u: string) => void } }).happyDOM.setURL(url)
}

function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body } as Response
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
  document.body.innerHTML = ''
  setPageUrl('http://office.test:3174/')
})

beforeEach(() => {
  setPageUrl('http://office.test:3174/')
})

describe('folder links', () => {
  it('builds the shared-folder link from a relative or absolute folder path', () => {
    expect(revealFolderUrl('Acme/Data Engineer')).toBe('smb://mini1.local/Resumes/2026/Acme/Data%20Engineer')
    expect(revealFolderUrl('/Users/someone/Desktop/Resumes/2026/Acme/')).toBe('smb://mini1.local/Resumes/2026/Acme')
    expect(revealFolderUrl('/Users/someone/Desktop/Resumes/2026/')).toBe('smb://mini1.local/Resumes/2026')
    expect(revealFolderUrl('smb://mini1.local/Resumes/2026/Acme')).toBe('smb://mini1.local/Resumes/2026/Acme')
  })

  it('has no link for a missing folder or a path outside the résumé folders', () => {
    expect(revealFolderUrl()).toBeNull()
    expect(revealFolderUrl('   ')).toBeNull()
    expect(revealFolderUrl('/tmp/elsewhere')).toBeNull()
  })

  it('uses the local Finder helper when the browser is on the server Mac', () => {
    expect(isClientOnServer()).toBe(false)
    setPageUrl('http://127.0.0.1:3174/')
    expect(isClientOnServer()).toBe(true)
    expect(revealFolderUrl('Acme/Data Engineer')).toBe(
      `revealfolder://reveal?path=${encodeURIComponent('~/Desktop/Resumes/2026/Acme/Data Engineer')}`,
    )
    // A share on another machine is left as it is.
    expect(folderHref('smb://elsewhere.local/Share/x')).toBe('smb://elsewhere.local/Share/x')
  })

  it('believes the dev server over the page hostname about where the browser runs', async () => {
    vi.resetModules()
    const fresh = await import('./links')
    setPageUrl('http://mini1.local:3174/')

    // A failed request leaves the hostname rule in place.
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')))
    await fresh.detectClientOnServer()
    expect(fresh.isClientOnServer()).toBe(false)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, false, 500)))
    await fresh.detectClientOnServer()
    expect(fresh.isClientOnServer()).toBe(false)

    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ onServer: true }))
    vi.stubGlobal('fetch', fetchMock)
    await fresh.detectClientOnServer()
    expect(fetchMock).toHaveBeenCalledWith('/__client-on-server', { cache: 'no-store' })
    expect(fresh.isClientOnServer()).toBe(true)
    expect(fresh.folderHref('smb://mini1.local/Resumes/2026/Acme')).toMatch(/^revealfolder:\/\/reveal\?path=/)

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ onServer: false })))
    await fresh.detectClientOnServer()
    setPageUrl('http://localhost:3174/')
    expect(fresh.isClientOnServer()).toBe(false)
  })

  it('opens a helper link in a hidden frame and removes it afterwards', () => {
    vi.useFakeTimers()
    // happy-dom does not load frames (and logs that it will not), so the frame is caught on its way in.
    const append = vi.spyOn(document.body, 'appendChild').mockImplementation((node) => node)
    openLocalUrl('revealfolder://reveal?path=x')
    const frame = append.mock.calls[0][0] as HTMLIFrameElement
    expect(frame.tagName).toBe('IFRAME')
    expect(frame.getAttribute('src')).toBe('revealfolder://reveal?path=x')
    expect(frame.style.display).toBe('none')
    const remove = vi.spyOn(frame, 'remove')
    vi.advanceTimersByTime(4_999)
    expect(remove).not.toHaveBeenCalled()
    vi.advanceTimersByTime(1)
    expect(remove).toHaveBeenCalledTimes(1)
  })
})

describe('simple links', () => {
  it('links to the communications export only when company and title are known', () => {
    expect(viewCommunicationsUrl('Acme & Co', 'Data Engineer')).toBe('/api/view-comms?company=Acme%20%26%20Co&title=Data%20Engineer')
    expect(viewCommunicationsUrl('Acme', ' ')).toBeNull()
    expect(viewCommunicationsUrl(undefined, 'Data Engineer')).toBeNull()
  })

  it('sends the lead key with the communications export when the card has one', () => {
    expect(viewCommunicationsUrl('Acme', 'Data Engineer', ' companytbd::role tbd ')).toBe(
      '/api/view-comms?company=Acme&title=Data%20Engineer&key=companytbd%3A%3Arole%20tbd',
    )
    expect(viewCommunicationsUrl('Acme', 'Data Engineer', '  ')).toBe('/api/view-comms?company=Acme&title=Data%20Engineer')
  })

  it('fills Gmail compose with recipient, subject, body and the tracked-inbox BCC', () => {
    const url = new URL(gmailComposeUrl('sam@globex.example', 'RE: ML Engineer', 'Hi Sam,\nThanks.'))
    expect(url.origin + url.pathname).toBe('https://mail.google.com/mail/u/1/')
    expect(url.searchParams.get('to')).toBe('sam@globex.example')
    expect(url.searchParams.get('su')).toBe('RE: ML Engineer')
    expect(url.searchParams.get('body')).toBe('Hi Sam,\nThanks.')
    expect(url.searchParams.get('bcc')).toMatch(/@gmail\.com$/)
    expect(url.searchParams.get('view')).toBe('cm')
  })

  it('searches Gmail for a query', () => {
    expect(gmailSearchUrl('"Sam Example"')).toBe('https://mail.google.com/mail/u/1/#search/%22Sam%20Example%22')
  })

  it('encodes helper queries with %20 and drops empty values', () => {
    expect(helperQuery({ key: 'acme::data engineer', empty: '', missing: undefined, note: 'a+b' })).toBe(
      'key=acme%3A%3Adata%20engineer&note=a%2Bb',
    )
  })

  it('builds sms and tel links from the digits', () => {
    expect(smsUrl('+1 (555) 010-0100')).toBe('sms:+15550100100')
    expect(callUrl('555.010.0100 x2')).toBe('tel:55501001002')
  })

  it('makes a valid HTML id and anchor from a lead key', () => {
    expect(leadAnchorId('acme inc::data engineer (remote)')).toBe('lead-acme-inc--data-engineer--remote-')
    expect(leadAnchorHref('acme::sre')).toBe('#lead-acme--sre')
  })

  it('formats a decision date, or shows what it was given', () => {
    expect(formatDecidedAt()).toBe('—')
    expect(formatDecidedAt('not-a-date-at-all')).toBe('not-a-date')
    expect(formatDecidedAt('2026-10-15T12:00:00')).toBe(
      new Date('2026-10-15T12:00:00').toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }),
    )
  })

  it('says where to copy from when there is no route', () => {
    expect(NO_ROUTE_STEP).toMatch(/^No email, LinkedIn or phone found\./)
    expect(EMPTY_REPLY_PLAN.routes).toEqual([])
  })
})

describe('helper URLs that log on the lead', () => {
  it('sets a status, with the sent message when there is one', () => {
    expect(leadStatusUrl('acme::sre', 'applied', '  via portal ')).toBe('leadstatus://set?key=acme%3A%3Asre&status=applied&reason=via%20portal')
    const withSent = new URL(leadStatusUrl('acme::sre', 'following_up', '', { channel: 'email', message: ' Checking in. ' }))
    expect(Object.fromEntries(withSent.searchParams)).toEqual({
      key: 'acme::sre',
      status: 'following_up',
      sent_channel: 'email',
      sent_message: 'Checking in.',
    })
  })

  it('stores pasted text on an inferred reply', () => {
    expect(Object.fromEntries(new URL(fillReplyUrl('acme::sre', 42, ' What I wrote. ')).searchParams)).toEqual({
      key: 'acme::sre',
      fill_reply: '42',
      sent_message: 'What I wrote.',
    })
  })

  it('declines a lead with or without a letter', () => {
    const letter = new URL(declineUrl('acme::sre', 'rate', ' too low ', { channel: 'email', letter: true, letterText: ' No thank you. ' }))
    expect(letter.protocol).toBe('declinelead:')
    expect(Object.fromEntries(letter.searchParams)).toEqual({
      key: 'acme::sre',
      reason: 'rate',
      note: 'too low',
      channel: 'email',
      letter_text: 'No thank you.',
    })
    const silent = new URL(declineUrl('acme::sre', 'onsite', '', { channel: 'email', letter: false, letterText: 'ignored' }))
    expect(Object.fromEntries(silent.searchParams)).toEqual({ key: 'acme::sre', reason: 'onsite', letter: '0' })
  })

  it('declines an unmatched pitch by message id instead of lead key', () => {
    const url = new URL(
      declineUrl('', 'other', '', {
        channel: 'linkedin',
        letter: false,
        messageId: 'gmail-55',
        company: 'Acme',
        title: 'SRE',
        contactName: 'Pat Example',
      }),
    )
    expect(Object.fromEntries(url.searchParams)).toEqual({
      message_id: 'gmail-55',
      reason: 'other',
      channel: 'linkedin',
      letter: '0',
      company: 'Acme',
      title: 'SRE',
      contact_name: 'Pat Example',
    })
  })

  it('sends a text and then sets a status or declines', () => {
    const status = new URL(sendTextUrl('acme::sre', '+15550100100', 'Pat', 'Hello', { status: 'applied' }))
    expect(status.protocol).toBe('sendtext:')
    expect(Object.fromEntries(status.searchParams)).toEqual({
      key: 'acme::sre',
      to: '+15550100100',
      name: 'Pat',
      message: 'Hello',
      status: 'applied',
    })
    const decline = new URL(sendTextUrl('acme::sre', '+15550100100', 'Pat', 'No', { declineReason: 'rate', declineNote: 'low' }))
    expect(decline.searchParams.get('decline_reason')).toBe('rate')
    expect(decline.searchParams.get('decline_note')).toBe('low')
    expect(new URL(sendTextUrl('k', '1', 'n', 'm', { declineReason: 'rate' })).searchParams.has('decline_note')).toBe(false)
  })

  it('records a reply to an unmatched message, on LinkedIn unless told otherwise', () => {
    expect(new URL(recordReplyUrl('gmail-55', 'Pat', 'Thanks')).searchParams.get('channel')).toBe('linkedin')
    expect(Object.fromEntries(new URL(recordReplyUrl('gmail-55', 'Pat', 'Thanks', 'email')).searchParams)).toEqual({
      message_id: 'gmail-55',
      name: 'Pat',
      text: 'Thanks',
      channel: 'email',
    })
  })

  it('saves a contact found by searching', () => {
    const url = new URL(
      saveContactUrl('acme::sre', { name: ' Pat Example ', email: ' pat@acme.example ', phone: '', linkedin: ' https://www.linkedin.com/in/pat-example ', role: 'recruiter' }),
    )
    expect(Object.fromEntries(url.searchParams)).toEqual({
      key: 'acme::sre',
      contact_name: 'Pat Example',
      contact_email: 'pat@acme.example',
      contact_linkedin: 'https://www.linkedin.com/in/pat-example',
      contact_role: 'recruiter',
    })
  })

  it('knows which links are logged by posting to the API', () => {
    expect(isLoggedSendHref('leadstatus://set?key=k')).toBe(true)
    expect(isLoggedSendHref('recordreply://record?message_id=m')).toBe(true)
    expect(isLoggedSendHref('declinelead://decline?key=k')).toBe(true)
    expect(isLoggedSendHref('sendtext://send?key=k')).toBe(false)
    expect(isLoggedSendHref('https://example.test/')).toBe(false)
    expect(isLoggedSendHref('not a url')).toBe(false)
  })
})

describe('sendEmailFromPage', () => {
  const EMAIL = { to: 'pat@acme.example', subject: 'RE: Acme Data Engineer' }

  it('posts the message, the log fields and the folder to attach, and returns what happened', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({ ok: true, from: 'shawn.becker@spexture.com', to: EMAIL.to, attached: ['Resume.docx'], filed: true, logged: true }),
    )
    vi.stubGlobal('fetch', fetchMock)
    const logHref = leadStatusUrl('acme::data engineer', 'new', '', { channel: 'email', message: 'Hi Pat' })

    const sent = await sendEmailFromPage(EMAIL, 'Hi Pat', { logHref, attachFolder: '/packages/Acme' })

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/send-email')
    expect(init.headers).toEqual({ 'Content-Type': 'application/json' })
    expect(JSON.parse(init.body)).toEqual({
      to: EMAIL.to,
      subject: EMAIL.subject,
      body: 'Hi Pat',
      attach_folder: '/packages/Acme',
      log: { scheme: 'leadstatus', key: 'acme::data engineer', status: 'new', sent_channel: 'email', sent_message: 'Hi Pat' },
    })
    expect(sent).toEqual({
      from: 'shawn.becker@spexture.com',
      to: EMAIL.to,
      attached: ['Resume.docx'],
      filed: true,
      logged: true,
      logError: undefined,
      warning: undefined,
    })
  })

  it('sends without log fields when there is no helper link, and fills in what the answer leaves out', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true, logError: 'no lead' }))
    vi.stubGlobal('fetch', fetchMock)

    const sent = await sendEmailFromPage(EMAIL, 'Hi Pat', { logHref: 'https://example.test/not-a-helper' })

    expect(JSON.parse(fetchMock.mock.calls[0][1].body).log).toBeUndefined()
    expect(sent).toEqual({
      from: 'shawn.becker@spexture.com',
      to: EMAIL.to,
      attached: [],
      filed: false,
      logged: false,
      logError: 'no lead',
      warning: undefined,
    })
  })

  it('passes on why the message did not go', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ ok: false, error: 'That is not one email address.' }, false, 400)))
    await expect(sendEmailFromPage(EMAIL, 'Hi')).rejects.toThrow('That is not one email address.')

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, false, 500)))
    await expect(sendEmailFromPage(EMAIL, 'Hi')).rejects.toThrow('The message was not sent.')
  })

  it('does not claim nothing was sent when no answer comes back', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')))
    await expect(sendEmailFromPage(EMAIL, 'Hi')).rejects.toThrow('No answer from mini1. Check the Spexture Sent folder before sending again.')

    const unreadable = { ok: false, status: 502, json: async () => Promise.reject(new Error('not json')) } as unknown as Response
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(unreadable))
    await expect(sendEmailFromPage(EMAIL, 'Hi')).rejects.toThrow('No answer from mini1. Check the Spexture Sent folder before sending again.')
  })

  it('passes on a warning about a message that did go', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ ok: true, logged: true, filed: true, warning: 'The mail server refused the copy to x@example.test.' })))
    expect((await sendEmailFromPage(EMAIL, 'Hi')).warning).toBe('The mail server refused the copy to x@example.test.')
  })
})

describe('postLoggedSend', () => {
  it('posts the helper link as JSON fields to the local API', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    await postLoggedSend(leadStatusUrl('acme::data engineer', 'applied', '', { channel: 'email', message: 'Sent it.' }))
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/message-sent')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({
      scheme: 'leadstatus',
      key: 'acme::data engineer',
      status: 'applied',
      sent_channel: 'email',
      sent_message: 'Sent it.',
    })
  })

  it('reports the API error text', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ ok: false, error: 'No such lead.' })))
    await expect(postLoggedSend('leadstatus://set?key=k')).rejects.toThrow('No such lead.')
  })

  it('has a fallback message for a failed status with no error text', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, false, 500)))
    await expect(postLoggedSend('leadstatus://set?key=k')).rejects.toThrow('Could not log the message on mini1.')
  })

  it('says so when the API cannot be reached', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    await expect(postLoggedSend('leadstatus://set?key=k')).rejects.toThrow('Could not reach mini1 to log the message.')
  })
})

describe('sender details', () => {
  it('accepts a person address and rejects role mailboxes, relays and job boards', () => {
    expect(isPersonEmail(' Pat.Example@acme.example ')).toBe(true)
    for (const address of [
      'careers@acme.example',
      'no-reply@acme.example',
      'abc123@reply.linkedin.com',
      'jobs@mail.greenhouse.io',
      'not an address',
    ]) {
      expect(isPersonEmail(address)).toBe(false)
    }
  })

  it('pulls email, phone and LinkedIn profile out of a signature', () => {
    const text = [
      'Thanks for your time.',
      'Pat Example | Acme Staffing',
      'Reply to careers@acme.example or pat.example@acme.example.',
      'Direct: (555) 010-0142',
      'https://www.linkedin.com/in/pat-example-1a2b3c/',
    ].join('\n')
    expect(extractSenderDetails(text)).toEqual({
      email: 'pat.example@acme.example',
      phone: '(555) 010-0142',
      linkedin: 'https://www.linkedin.com/in/pat-example-1a2b3c/',
    })
    expect(extractSenderDetails('No contact details here.')).toEqual({ email: '', phone: '', linkedin: '' })
  })

  it('offers one search link per known detail', () => {
    const links = senderSearchLinks({
      name: 'Pat Example',
      email: 'pat@acme.example',
      phone: '555-010-0142',
      company: 'Acme (end-client TBD)',
      title: 'Data Engineer',
    })
    expect(links.map((l) => l.label)).toEqual([
      'Gmail: pat@acme.example',
      'LinkedIn: sender',
      'Web: sender',
      'Web: email',
      'Web: phone',
      'Web: company + role',
      'LinkedIn Jobs: role',
    ])
    expect(links[1].href).toBe('https://www.linkedin.com/search/results/people/?keywords=Pat%20Example%20Acme')
    expect(links[5].href).toBe(`https://www.google.com/search?q=${encodeURIComponent('Acme Data Engineer job')}`)
    expect(links[6].href).toBe('https://www.linkedin.com/jobs/search/?keywords=Data%20Engineer%20Acme')
  })

  it('searches Gmail by name when there is no email, and ignores placeholder fields', () => {
    const links = senderSearchLinks({ name: 'Pat Example', company: 'TBD', title: 'Role TBD' })
    expect(links.map((l) => l.label)).toEqual(['Gmail: Pat Example', 'LinkedIn: sender', 'Web: sender'])
    expect(links[0].href).toBe(gmailSearchUrl('"Pat Example"'))
    expect(senderSearchLinks({})).toEqual([])
    expect(senderSearchLinks({ title: 'SRE' }).map((l) => l.label)).toEqual(['Web: company + role', 'LinkedIn Jobs: role'])
  })
})

describe('sendRoutes', () => {
  function plan(routes: ReplyRoute[], over: Partial<ReplyPlan> = {}): ReplyPlan {
    return {
      channel: 'email',
      recipient: { name: 'Pat Example', email: '', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
      subject: 'RE: Acme Data Engineer',
      hasRecruiter: true,
      recruiterOwned: true,
      routes,
      ...over,
    }
  }
  const sender = { company: 'Acme', title: 'Data Engineer' }
  const THREAD = 'https://www.linkedin.com/messaging/thread/2-test/'

  it('describes an email route the page sends itself, with Gmail as the last resort', () => {
    const [route] = sendRoutes({ plan: plan([{ kind: 'compose', channel: 'email', to: 'pat@acme.example' }]), sender })
    expect(route).toMatchObject({
      channel: 'email',
      button: 'Email Pat',
      label: 'Send message to Pat Example <pat@acme.example> for Acme — Data Engineer',
      how: 'email',
      to: 'pat@acme.example',
      prefilled: true,
    })
    expect(route.step).toBe(
      'Click "Email Pat", check the recipient, then press Send now. It goes out from shawn.becker@spexture.com.',
    )
    expect(route.email).toEqual({ to: 'pat@acme.example', subject: 'RE: Acme Data Engineer' })
    const href = new URL(route.href('Hello there'))
    expect(href.searchParams.get('to')).toBe('pat@acme.example')
    expect(href.searchParams.get('su')).toBe('RE: Acme Data Engineer')
    expect(href.searchParams.get('body')).toBe('Hello there')
  })

  it('addresses a doctor formally and falls back to the address when no name is known', () => {
    const doctor = sendRoutes({
      plan: plan([{ kind: 'compose', channel: 'email', to: 'lee@acme.example' }], {
        recipient: { name: 'Dr. Lee Example', email: '', phone: '', threadUrl: '', linkedinUrl: '', via: '' },
      }),
      sender: { company: 'Acme' },
    })[0]
    expect(doctor.button).toBe('Email Dr. Example')
    expect(doctor.label).toBe('Send message to Dr. Lee Example <lee@acme.example> for Acme')

    const nameless = sendRoutes({
      plan: plan([{ kind: 'compose', channel: 'email', to: 'pat@acme.example' }], { recipient: EMPTY_REPLY_PLAN.recipient }),
      sender: { title: 'Data Engineer' },
    })[0]
    expect(nameless.button).toBe('Email pat@acme.example')
    expect(nameless.label).toBe('Send message to pat@acme.example for Data Engineer')

    const nameIsAddress = sendRoutes({
      plan: plan([{ kind: 'compose', channel: 'email', to: 'pat@acme.example' }], { recipient: EMPTY_REPLY_PLAN.recipient }),
      sender: { name: 'PAT@acme.example' },
    })[0]
    expect(nameIsAddress.label).toBe('Send message to pat@acme.example')
    expect(nameIsAddress.button).toBe('Email PAT@acme.example')
  })

  it('describes thread, profile, notification and Gmail-thread routes as copy-then-paste', () => {
    const routes = sendRoutes({
      plan: plan([
        { kind: 'thread', channel: 'linkedin', to: THREAD, linkedin: true },
        { kind: 'thread', channel: 'other', to: 'https://ats.example/thread/9' },
        { kind: 'profile', channel: 'linkedin', to: 'https://www.linkedin.com/in/pat-example' },
        { kind: 'notification', channel: 'linkedin', to: 'https://mail.google.com/mail/u/1/#inbox/abc' },
        { kind: 'gmail_thread', channel: 'email', to: 'https://mail.google.com/mail/u/1/#inbox/def' },
      ]),
      sender,
    })
    expect(routes.map((r) => r.button)).toEqual([
      'Reply on LinkedIn',
      'Reply in the thread',
      'Message Pat on LinkedIn',
      'Open LinkedIn notification',
      'Reply in Gmail',
    ])
    expect(routes.map((r) => r.how)).toEqual([
      'LinkedIn thread',
      'thread',
      'LinkedIn profile',
      'LinkedIn (via the notification email)',
      'email thread',
    ])
    expect(routes.every((r) => r.prefilled === false)).toBe(true)
    expect(routes.map((r) => r.href('ignored'))).toEqual(routes.map((r) => r.to))
    expect(routes[0].label).toBe('Send message in the LinkedIn thread with Pat Example for Acme — Data Engineer')
    expect(routes[0].note).toBe('Paste into the thread.')
    expect(routes[1].note).toBeUndefined()
    expect(routes[1].channel).toBe('other')
    expect(routes[3].label).toBe('Answer Pat Example on LinkedIn for Acme — Data Engineer')
    expect(routes[4].label).toBe('Reply in the email thread with Pat Example for Acme — Data Engineer')
  })

  it('describes a company inbox, a text and a call', () => {
    const routes = sendRoutes({
      plan: plan([
        { kind: 'company', channel: 'email', to: 'team@acme.example', name: 'Acme Talent' },
        { kind: 'company', channel: 'email', to: 'team@acme.example' },
        { kind: 'text', channel: 'other', to: '+1 555 010 0142' },
        { kind: 'call', channel: 'other', to: '(555) 010-0143' },
      ]),
      sender,
    })
    expect(routes[0].label).toBe('Send message to Acme Talent <team@acme.example> about Data Engineer')
    expect(routes[0].button).toBe('Email Acme')
    expect(routes[1].label).toBe('Send message to Acme <team@acme.example> about Data Engineer')
    expect(new URL(routes[0].href('Body')).searchParams.get('to')).toBe('team@acme.example')
    expect(routes[2]).toMatchObject({ button: 'Text Pat', how: 'text', prefilled: true, sendsAndLogs: true })
    expect(routes[2].href('x')).toBe('sms:+15550100142')
    expect(routes[3]).toMatchObject({ button: 'Call Pat', how: 'call', prefilled: false })
    expect(routes[3].label).toBe('Call Pat Example at (555) 010-0143 (office line — not textable) for Acme — Data Engineer')
    expect(routes[3].href('x')).toBe('tel:5550100143')
  })

  it('uses plain wording when nobody and nothing is known', () => {
    const routes = sendRoutes({
      plan: plan(
        [
          { kind: 'profile', channel: 'linkedin', to: 'https://www.linkedin.com/in/someone' },
          { kind: 'company', channel: 'email', to: 'team@acme.example' },
          { kind: 'text', channel: 'other', to: '5550100142' },
        ],
        { recipient: EMPTY_REPLY_PLAN.recipient },
      ),
      sender: {},
    })
    expect(routes[0].button).toBe('Message them on LinkedIn')
    expect(routes[0].label).toBe('Send message to the recruiter on LinkedIn')
    expect(routes[1].label).toBe('Send message to team@acme.example <team@acme.example> about the role')
    expect(routes[1].button).toBe('Email team@acme.example')
    expect(routes[2].button).toBe('Text 5550100142')
  })
})

describe('scrollToLeadRow', () => {
  it('scrolls to the row once it is laid out and puts its id in the address bar', () => {
    const frames: FrameRequestCallback[] = []
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb))
    scrollToLeadRow('acme::sre')

    // First frame: the row is not on the page yet, so it tries again.
    frames.shift()!(0)
    expect(frames).toHaveLength(1)

    const rowEl = document.createElement('div')
    rowEl.id = leadAnchorId('acme::sre')
    rowEl.getClientRects = () => [{}] as unknown as DOMRectList
    rowEl.scrollIntoView = vi.fn()
    document.body.appendChild(rowEl)
    frames.shift()!(16)

    expect(rowEl.scrollIntoView).toHaveBeenCalledWith({ behavior: 'auto', block: 'center' })
    expect(window.location.hash).toBe('#lead-acme--sre')
    expect(frames).toHaveLength(0)
  })

  it('gives up after two seconds when the row never appears', () => {
    const frames: FrameRequestCallback[] = []
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb))
    const now = vi.spyOn(performance, 'now').mockReturnValue(1_000)
    scrollToLeadRow('nobody::nothing')
    frames.shift()!(0)
    expect(frames).toHaveLength(1)
    now.mockReturnValue(3_500)
    frames.shift()!(0)
    expect(frames).toHaveLength(0)
  })
})
