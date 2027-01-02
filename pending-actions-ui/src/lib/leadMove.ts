/** Where a lead went after Message sent, Package sent or a status change
 * (2027-01-01): the page follows it to its new row and says how it moved,
 * so Shawn does not refresh, scroll back and compare row numbers himself. */

export type MoveRow = {
  id: string
  normalizedKey?: string
  company?: string
  title?: string
  todayLabel?: string
}

/** The row's number as the list shows it (1-based), or 0 when not in it. */
export function rowNumber(rows: MoveRow[], key: string): number {
  const i = rows.findIndex((r) => r.normalizedKey === key || r.id === key)
  return i + 1
}

/** The lead a row action was for: its key and the number it had before. */
export function followFrom(rows: MoveRow[], itemId: string): { key: string; from: number; name: string } | null {
  const i = rows.findIndex((r) => r.id === itemId || r.normalizedKey === itemId)
  if (i < 0) return null
  const row = rows[i]
  if (!row.normalizedKey) return null
  return { key: row.normalizedKey, from: i + 1, name: leadName(row) }
}

function leadName(row: MoveRow): string {
  return [row.company, row.title].filter(Boolean).join(' — ') || 'This lead'
}

/** "Acme — Data Engineer: now in Waiting on recruiter, status New · moved down from #5 to #14". */
export function describeMove(opts: {
  name: string
  from: number
  to: number
  section?: string
  status?: string
  otherList?: string
}): string {
  const where = [opts.section ? `now in ${opts.section}` : '', opts.status ? `status ${opts.status}` : '']
    .filter(Boolean)
    .join(', ')
  let moved: string
  if (!opts.to) moved = opts.otherList ? `moved to ${opts.otherList}` : 'no longer in this list'
  else if (opts.otherList) moved = `moved to ${opts.otherList}, #${opts.to}`
  else if (opts.to > opts.from) moved = `moved down from #${opts.from} to #${opts.to}`
  else if (opts.to < opts.from) moved = `moved up from #${opts.from} to #${opts.to}`
  else moved = `still #${opts.to}`
  return `${opts.name}: ${[where, moved].filter(Boolean).join(' · ')}`
}
