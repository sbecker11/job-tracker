<!-- Location: job-tracker/tools/pending-actions-ui-server/README.md — part of the job-tracker repo (sbecker11/job-tracker) -->
# pending-actions-ui LaunchAgent

Keeps the React pending-actions Vite server running across login/reboot.

Also documented in:

- `AGENTS.md` (local-helpers one-liner)
- `docs/REFERENCE.md` → “Pending-actions React UI (LaunchAgent)”
- `PRIMER.md` → “React pending-actions UI (login/reboot LaunchAgent)”

## Install / stop

```bash
./tools/pending-actions-ui-server/install.sh   # start now + on reboot; also installs URL handlers
./tools/pending-actions-ui-server/stop.sh      # unload until re-installed
./tools/install-pending-action-handlers.sh     # URL handlers only (Regenerate, folders, …)
```

Manual (no agent): `cd pending-actions-ui && npm run dev`

## Implementation

| Piece | Role |
|---|---|
| `run.sh` | launchd program — frees port 3174, then execs local `vite` on `127.0.0.1:3174`; starts find-mail API only if `:3175` is not already listening |
| `run-api.sh` | launchd program for Find JD email — `scripts/find_mail_api.py` on `127.0.0.1:3175` |
| `install.sh` | writes both plists under `~/Library/LaunchAgents/`, bootstraps the agents, then runs `tools/install-pending-action-handlers.sh` |
| `stop.sh` | `launchctl bootout` for UI + API (leaves plists in place) |
| `pending-actions-ui/vite.config.ts` | pins `host`/`port`/`strictPort` so the bookmark stays stable |

Plist behavior: `RunAtLoad=true` (login/reboot), `KeepAlive=true` (restart if Vite exits), `ThrottleInterval=10`. `install.sh` bakes the current `node` absolute path into `EnvironmentVariables` because launchd does not source nvm.

| | |
|---|---|
| URL | http://127.0.0.1:3174/ |
| Find-mail API | http://127.0.0.1:3175/api/find-mail?q= |
| Label | `com.sbecker11.job-tracker.pending-actions-ui` |
| API label | `com.sbecker11.job-tracker.find-mail-api` |
| Plist | `~/Library/LaunchAgents/com.sbecker11.job-tracker.pending-actions-ui.plist` |
| API plist | `~/Library/LaunchAgents/com.sbecker11.job-tracker.find-mail-api.plist` |
| Logs | `pending-actions-ui/logs/launchd.{out,err}.log` |
| API logs | `pending-actions-ui/logs/find-mail-api.launchd.{out,err}.log` |

## Open from another machine on the home network

```bash
PENDING_ACTIONS_UI_HOST=:: PENDING_ACTIONS_UI_ALLOWED_HOSTS=mini1.local,mini1 \
  ./tools/pending-actions-ui-server/install.sh
```

Then browse to `http://mini1.local:3174/` (IP addresses always work). Use `::`, not `0.0.0.0`: on macOS `::` accepts IPv6 and IPv4, and `mini1.local` resolves to IPv6 first, so an IPv4-only listener fails from Chrome (2026-12-16). If the page is ever local-only, it shows a red banner saying so, `run.sh` logs a WARNING to `logs/launchd.err.log`, and `install.sh` prints one. Both values are saved in the plist, and a plain re-run of `install.sh` keeps them; pass `PENDING_ACTIONS_UI_HOST=127.0.0.1` to go back to local-only. The find-mail API stays on `127.0.0.1` (`FIND_MAIL_API_HOST`), but Vite proxies `/api` to it, so anyone on the LAN can use the page's lookups and LinkedIn-paste endpoint — use this on a trusted network only. "View comms" opens files on the machine running the server.

After an `nvm` Node upgrade, re-run `install.sh` so the plist picks up the new `node` path.

Check status: `launchctl print "gui/$(id -u)/com.sbecker11.job-tracker.pending-actions-ui"`
