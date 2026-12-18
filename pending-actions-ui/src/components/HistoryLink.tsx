import { useState, type MouseEvent } from 'react'
import { viewCommunicationsUrl } from '../lib/links'

const RESTART_HINT =
  'History is opened by the local API on 127.0.0.1:3175 — restart it with: ' +
  'launchctl kickstart -k gui/$(id -u)/com.sbecker11.job-tracker.find-mail-api'

async function fetchViewComms(href: string): Promise<void> {
  const urls = [href, href.startsWith('http') ? href : `http://127.0.0.1:3175${href}`]
  // Which failure to show (2026-12-18): the API's own message, else an HTTP
  // status the API answered with, else the FIRST failure. The first try goes
  // through this page's /api proxy, whose 502 means the API is down; the
  // 127.0.0.1 fallback only works on the server Mac and otherwise just says
  // "Failed to fetch", which used to hide the real cause.
  let apiErr = ''
  let statusErr = ''
  let firstErr = ''
  for (const url of urls) {
    try {
      const res = await fetch(url, { cache: 'no-store' })
      const payload = (await res.json().catch(() => ({}))) as { error?: string; ok?: boolean }
      if (!res.ok || payload.ok === false) {
        if (payload.error) apiErr ||= payload.error
        else if (res.status === 502 || res.status === 504) firstErr ||= 'The find-mail API (port 3175) is not running'
        else statusErr ||= `${res.status} from ${url}`
        continue
      }
      return
    } catch (err) {
      firstErr ||= err instanceof Error ? err.message : String(err)
    }
  }
  throw new Error(`${apiErr || statusErr || firstErr || 'The find-mail API is not running'}. ${RESTART_HINT}`)
}

/** Export + open the communications ODT via HTTP so Cursor's browser does not
 * need the viewcomms:// helper (that scheme fails with "no application set"). */
export function HistoryLink({
  company,
  title,
  normalizedKey,
  label = 'History',
  className = 'btn',
  titleAttr = 'Export and open full communications ODT for this lead',
}: {
  company?: string
  title?: string
  normalizedKey?: string
  label?: string
  className?: string
  titleAttr?: string
}) {
  const href = viewCommunicationsUrl(company, title, normalizedKey)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (!href) return null

  const onClick = async (e: MouseEvent<HTMLAnchorElement>) => {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      await fetchViewComms(href)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <a className={className} href={href} onClick={onClick} title={titleAttr} aria-busy={busy}>
        {busy ? 'Opening…' : label}
      </a>
      {error ? <span className="find-mail-error">{error}</span> : null}
    </>
  )
}
