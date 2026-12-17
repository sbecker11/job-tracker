// Location: job-tracker/pending-actions-ui/src/components/LocalOnlyBanner.tsx
const FIX =
  'PENDING_ACTIONS_UI_HOST=:: PENDING_ACTIONS_UI_ALLOWED_HOSTS=mini1.local,mini1 tools/pending-actions-ui-server/install.sh'

/** Shown when the Vite server listens on loopback only — the page still works
 * here, but http://mini1.local:3174/ and HomeOffice can't connect (2026-12-16). */
export function LocalOnlyBanner({ address }: { address: string | null }) {
  if (!address) return null
  return (
    <div className="banner error local-only" role="alert">
      <strong>Local-only.</strong> This page's server listens on {address}, so mini1.local and other
      computers can't open it. To fix, run in job-tracker: <code>{FIX}</code>
    </div>
  )
}
