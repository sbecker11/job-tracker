import { useEffect, useState, type FormEvent } from 'react'

/** One lead from GET /api/find-lead (pipeline/find_lead.py). */
export type FoundLead = {
  normalized_key: string
  company: string
  title: string
  status: string
  recruiter: string
  summary: string[]
}

export type FindLeadResult = {
  query: string
  leads: FoundLead[]
  total?: number
  error: string
}

async function fetchFindLead(query: string): Promise<FindLeadResult> {
  let res: Response
  try {
    res = await fetch(`/api/find-lead?q=${encodeURIComponent(query)}`, { cache: 'no-store' })
  } catch (err) {
    throw new Error(
      `${err instanceof Error ? err.message : String(err)}. Start: python scripts/find_mail_api.py — or re-run tools/pending-actions-ui-server/install.sh`,
    )
  }
  if (!res.ok) throw new Error(`Find lead failed (${res.status}).`)
  return (await res.json()) as FindLeadResult
}

/** True when a key press belongs to a field Shawn is typing in. */
function typingIn(target: EventTarget | null): boolean {
  const el = target as HTMLElement | null
  if (!el || !el.tagName) return false
  const tag = el.tagName.toLowerCase()
  return tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable
}

/** "/" anywhere on the page (not while typing) puts the cursor in Find lead. */
export function onSlashFocus(event: KeyboardEvent): void {
  if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey || typingIn(event.target)) return
  const box = document.getElementById('find-lead-q') as HTMLInputElement | null
  if (!box) return
  event.preventDefault()
  box.focus()
  box.select()
}

/** "following_up" → "following up", for the Open lead button. */
export function statusLabel(status: string): string {
  return (status || 'unknown').replace(/_/g, ' ')
}

/** "Find lead" (2026-12-28): every lead, any status, by company, title or
 * recruiter — each with a short history and an Open lead (status) button. */
export function FindLead({ onOpenLead }: { onOpenLead: (normalizedKey: string) => void }) {
  useEffect(() => {
    window.addEventListener('keydown', onSlashFocus)
    return () => window.removeEventListener('keydown', onSlashFocus)
  }, [])
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<FindLeadResult | null>(null)

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault()
    const q = query.trim()
    if (q.length < 2) {
      setError('Type at least 2 characters.')
      setResult(null)
      return
    }
    setBusy(true)
    setError('')
    try {
      const payload = await fetchFindLead(q)
      setResult(payload)
      if (payload.error) setError(payload.error)
    } catch (err) {
      setResult(null)
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  const shown = result?.leads.length ?? 0
  const total = result?.total ?? shown

  return (
    <section className="find-mail find-lead" aria-label="Find lead">
      <form className="find-mail-form" onSubmit={onSubmit}>
        <label htmlFor="find-lead-q">Find lead</label>
        <div className="find-mail-row">
          <input
            id="find-lead-q"
            className="archive-search find-mail-input"
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Company, title or recruiter — e.g. adobe forward  (press / to jump here)"
            autoComplete="off"
          />
          <button type="submit" className="btn link regen-btn" disabled={busy}>
            {busy ? 'Finding…' : 'Find lead'}
          </button>
        </div>
      </form>
      {error && <p className="find-mail-error">{error}</p>}
      {result && !result.error && (
        <div className="find-mail-results">
          <div className="find-mail-group">
            <h3>
              {shown === 0
                ? 'No lead matched — try fewer words or another spelling.'
                : total > shown
                  ? `${total} leads matched — showing the ${shown} most recently active`
                  : `${shown} ${shown === 1 ? 'lead' : 'leads'} matched`}
            </h3>
            {shown > 0 && (
              <ul>
                {result.leads.map((lead) => (
                  <li key={lead.normalized_key}>
                    <div className="find-mail-hit-head">
                      <strong className="find-mail-lead-label">
                        {lead.company} — {lead.title}
                      </strong>
                      {lead.recruiter && <span className="find-mail-folder">{lead.recruiter}</span>}
                    </div>
                    {lead.summary.length > 0 && (
                      <ul className="find-lead-summary">
                        {lead.summary.map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    )}
                    <p className="find-mail-links">
                      <button type="button" className="btn link" onClick={() => onOpenLead(lead.normalized_key)}>
                        {`Open lead (${statusLabel(lead.status)})`}
                      </button>
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
