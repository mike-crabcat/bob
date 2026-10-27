# Tailscale serve + funnel — live configuration

**Why this file exists:** every ad-hoc change to serve/funnel has broken
something (paths dropped, dashboard exposed, Twilio webhooks unreachable).
This is the canonical snapshot + rebuild commands + rules. **Re-read it
before touching `tailscale serve`, and update it after every change.**

Snapshot date: **2026-10-24** (tailscale 1.86.2 — **the serve/funnel CLI
syntax changed in 1.86**; the rebuild commands below are the new
`--set-path` form, verified live). Re-capture the live truth any time with:

```bash
tailscale serve status
```

## Node facts

| | |
|---|---|
| Host | `mike-workstation` (100.73.201.65) |
| Tailnet | `mike@` → `tail94e30e.ts.net` |
| Public base URL | `https://mike-workstation.tail94e30e.ts.net` |
| Daemon | system `tailscaled.service` — serve config lives in node state, survives reboots |

## Vhost: 443 — **FUNNEL ON (public internet)**

Everything under this host is reachable by anyone on the internet. Each
line is load-bearing for a live integration. **There is deliberately NO
root (`/`) mount** — removed 2026-10-13: it served the whole :8420 API to
the internet (GET `/api/v1/contacts` returned the contact list; email,
call transcripts and `/openapi.json` were open too). Bob's API is public
only through the named paths below. Unmapped paths 404 at the funnel.

| Path | Upstream | Served by | What it is |
|---|---|---|---|
| `/voice` | `http://127.0.0.1:8420/voice` | `bob.service` | Browser realtime voice sessions (`/voice/realtime`) |
| `/files` | `http://127.0.0.1:8420/files` | `bob.service` | File serving |
| `/phone/twiml` | `http://127.0.0.1:8420/phone/twiml` | `bob.service` | **Twilio voice webhooks — must stay public** (Twilio POSTs here) |
| `/phone/media` | `http://127.0.0.1:8420/phone/media` | `bob.service` | **Twilio media-stream bridge — must stay public** |
| `/phone/status` | `http://127.0.0.1:8420/phone/status` | `bob.service` | Twilio call status callbacks |
| `/perth` | `http://127.0.0.1:8460` | `perth` (python, port 8460) | PERTH 2032 game |
| `/radio` | `http://127.0.0.1:8010/stream` | `bg-bob-fm.service` (`skills/radio/station.py`) | Bob's Pirate Radio stream mount |
| `/aus-legal` | `http://127.0.0.1:8017/mcp` | `bg-aus-legal.service` (`skills/aus-legal/scripts/aus_legal_mcp.py`) | Australian legal corpus MCP endpoint — bearer-gated (token = `BOB_AUS_LEGAL_TOKEN` / `skills/aus-legal/api_key`) |
| `/aus-legal/doc` | `http://127.0.0.1:8017/doc` | `bg-aus-legal.service` | Corpus doc text — **OPEN** (public law, clickable citation links), rate-limited 120/min across open routes (added 2026-10-02) |
| `/aus-legal/pdf` | `http://127.0.0.1:8017/pdf` | `bg-aus-legal.service` | Held eCourts WA judgment PDFs — **OPEN**, UUID-whitelisted, rate-limited (added 2026-10-02) |
| `/aus-legal/search` | `http://127.0.0.1:8017/search` | `bg-aus-legal.service` | Corpus search — bearer-gated (embedding compute + discovery) (added 2026-10-02) |
| `/aus-legal/cite` | `http://127.0.0.1:8017/cite` | `bg-aus-legal.service` | Citation lookup — bearer-gated (added 2026-10-02) |
| `/blackline` | `http://127.0.0.1:8788` | `bg-blackline.service` (`skills/blackline/blackline.py`) | Document-sanitisation UI (Helen's tool) — app-level password gate on ALL routes + 5-fail/10-min login lockout (added 2026-09-23 with the public mount); holds sensitive case data |
| `/radiotranscript` | `http://127.0.0.1:8011/radiotranscript` | radio transcript host (python, 8011) | Live radio transcript feed |
| `/share/d` | `http://127.0.0.1:8787/d` | `bg-share-files.service` (`skills/share-files/server.py`) | Bob's self-hosted expiring file links (share-files skill) — download path ONLY; upload/admin API (`/api/*`) stays loopback. Links are 256-bit unguessable, 5 min–7 day expiry, revocable (added 2026-10-09, Mike-approved public; replaced onlyfiles.com) |
| `/mystery-atlas` | `http://127.0.0.1:8466/mystery-atlas` | `mystery-atlas.service` (`skills/mystery-atlas/daemon/server.py`) | Read-only Mystery Atlas case maps — **OPEN** but per-game unguessable token (`/mystery-atlas/<token>/`), rate-limited; the game API (`/api/*`) stays loopback (added 2026-10-24 with `tailscale funnel --bg … --set-path`, funnel stayed on) |

Removed 2026-09-23: the three `/figurine/*` paths (upstream 8777) and
`/gnome` (upstream 8778, added 2026-09-22 by Bob for the smith-gnome share
without a doc update) — both local `http.server` upstreams were retired when
file sharing moved to the `share-files` skill (onlyfiles.com links; see
2026-09-23 changelog). The paths 502'd from the moment their servers died;
removal syntax that worked: `tailscale serve --https=443
--set-path=<path> --yes off` (note: `serve clear <svc:…>` is for service
proxies, not paths). Large-file sharing goes through the share-files skill
(self-hosted since 2026-10-09: `/share/d` above), so no other funnel file
paths should be re-added ad hoc.

## Vhost: 8443 — **tailnet only (NOT funnelled)**

| Path | Upstream | Served by | What it is |
|---|---|---|---|
| `/` | `http://127.0.0.1:5173` | `bob-ui.service` (vite dev server) | Dashboard SPA — **must stay tailnet-only** |
| `/blackline` | `http://127.0.0.1:8788` | `bg-blackline.service` (`skills/blackline/blackline.py`) | Document-sanitisation UI (Helen's tool) — tailnet-only by design: it holds sensitive case data |
| `/dashboard-next` | `http://127.0.0.1:5174/dashboard-next` | `bob-dash-next` (transient user unit: `trunk serve` in `~/bob-egui/dashboard/dash-web`) | **Experiment (2026-10-14):** egui/WASM rewrite of the dashboard, running beside the React one; its API calls go to `/dashboard/api` on this vhost (Vite proxy). Remove with `tailscale serve --https=8443 --set-path=/dashboard-next off` when the experiment ends |

**Incident 2026-09-23:** launching blackline, the funnel ROOT `/` was
re-mounted from 8420 → 8788 to make the bare tailnet URL serve the UI —
hijacking Bob's API root AND stripping the funnel (rule 8; Twilio webhooks
down for hours, compounded by the earlier figurine/gnome removals also
stripping it). Restored: root → 8420, funnel re-applied, blackline given
its own tailnet-only path on 8443 instead. **New services NEVER get the
funnel root — they get a named path, and tailnet-only unless public access
is the point.**

## Rules for changes

1. **Snapshot first:** `tailscale serve status | tee /tmp/serve-before.txt`.
2. **One path at a time**, then verify from OUTSIDE the tailnet (phone on
   mobile data, or `curl` from a non-tailnet host) — a path that works from
   inside the tailnet can still be funnel-broken.
3. **Never toggle funnel off on 443** to "fix" anything — the three
   `/phone/*` paths are Twilio's inbound webhooks; funnel-off silently kills
   all phone calls.
4. **Never move the dashboard (5173) onto the 443 funnel vhost.**
5. Upstream must listen on exactly the path serve forwards
   (`/radio` → `:8010/stream`, `/voice` → `:8420/voice`) — check the local
   port is listening before blaming serve: `ss -tlnp | grep <port>`.
6. Serve config survives reboots (node state) — a `systemctl restart
   tailscaled` is not needed and does not reset anything.
7. **Update this file after every change** (path table + snapshot date).
8. **1.86 CLI: any `tailscale serve` mutation on the 443 vhost STRIPS the
   funnel** ("Removing Funnel …:443" in the output — it does not ask).
   Confirmed live 2026-09-20 adding `/aus-legal` (~2 min funnel-off window).
   After EVERY serve change on 443, re-apply the funnel on a NAMED path —
   **never re-create the root mount** (it re-opens the whole API):
   `tailscale funnel --bg --https=443 --set-path=/voice --yes http://127.0.0.1:8420/voice`
   and confirm `tailscale funnel status` shows **Funnel on** and NO `/`
   line before walking away (verified 2026-10-13: removing `/` then this
   command = exactly one line gone from `serve status`, funnel back on). Adding a public path directly with `tailscale funnel --bg
   --https=443 --set-path=/x --yes <target>` (instead of `serve`) keeps the
   funnel on — verified 2026-10-09 adding `/share/d` (diff of `serve status`
   before/after = exactly the one new line, Funnel on throughout). Old-syntax commands (`tailscale funnel 443 on`,
   `tailscale serve --bg --https=443 /path target`) now error out.

## Rebuild from scratch

New (1.86) syntax, in this order — mounts first, funnel LAST (rule 8):

```bash
tailscale serve --bg --https=443 --set-path=/voice        --yes http://127.0.0.1:8420/voice
tailscale serve --bg --https=443 --set-path=/files        --yes http://127.0.0.1:8420/files
tailscale serve --bg --https=443 --set-path=/phone/twiml  --yes http://127.0.0.1:8420/phone/twiml
tailscale serve --bg --https=443 --set-path=/phone/media  --yes http://127.0.0.1:8420/phone/media
tailscale serve --bg --https=443 --set-path=/phone/status --yes http://127.0.0.1:8420/phone/status
tailscale serve --bg --https=443 --set-path=/perth        --yes http://127.0.0.1:8460
tailscale serve --bg --https=443 --set-path=/radio        --yes http://127.0.0.1:8010/stream
tailscale serve --bg --https=443 --set-path=/radiotranscript --yes http://127.0.0.1:8011/radiotranscript
tailscale serve --bg --https=443 --set-path=/aus-legal    --yes http://127.0.0.1:8017/mcp
tailscale serve --bg --https=443 --set-path=/aus-legal/doc   --yes http://127.0.0.1:8017/doc
tailscale serve --bg --https=443 --set-path=/aus-legal/pdf   --yes http://127.0.0.1:8017/pdf
tailscale serve --bg --https=443 --set-path=/aus-legal/search --yes http://127.0.0.1:8017/search
tailscale serve --bg --https=443 --set-path=/aus-legal/cite  --yes http://127.0.0.1:8017/cite
tailscale serve --bg --https=443 --set-path=/blackline   --yes http://127.0.0.1:8788
tailscale serve --bg --https=443 --set-path=/share/d     --yes http://127.0.0.1:8787/d
tailscale serve --bg --https=443 --set-path=/mystery-atlas --yes http://127.0.0.1:8466/mystery-atlas

# turn the whole 443 vhost public (the only funnel step — mounts above are
# tailnet-only until this runs). Anchor on a named path: NO root mount.
tailscale funnel --bg --https=443 --set-path=/voice --yes http://127.0.0.1:8420/voice

# tailnet-only dashboard on 8443 (serve, NOT funnel)
tailscale serve --bg --https=8443 --set-path=/ --yes http://127.0.0.1:5173
# egui dashboard experiment (tailnet-only)
tailscale serve --bg --https=8443 --set-path=/dashboard-next --yes http://127.0.0.1:5174/dashboard-next
```

(Re-check `tailscale serve --help` after upgrades — the syntax already
changed once, see rule 8.)

## Pending / planned

- **App-side gates (2026-10-13, defence in depth):** private GETs on :8420
  (`/api/v1`, `/phone/calls`, `/whatsapp/status`, `/openapi.json`, `/docs`)
  need the API token; `/voice/realtime` test mode needs the operator token
  (open the harness as `realtime.html?secret=…`); Twilio signatures on
  `/phone/twiml|status` are validated — `BOB_TWILIO_SIGNATURE=log` until a
  live call logs "valid", then flip to `enforce`.

- **aus-legal funnel — OUTSIDE verification still owed (2026-09-20):** the
  `/aus-legal` path is live and bearer-gated (verified 401-no-token /
  200-with-token from the box, via the tailnet-hairpin URL). Still needs one
  check from OUTSIDE the tailnet (phone on mobile data, rule 2), and Helen's
  first real attach: `claude mcp add --transport http --header
  "Authorization: Bearer <token>" aus-legal
  https://mike-workstation.tail94e30e.ts.net/aus-legal`. Token distributes
  out-of-band; it's `skills/aus-legal/api_key` on this box.
- Reboot note: the serve config survives reboots, but `bg-aus-legal.service`
  does not (transient bg unit) — after a reboot the public path 502s until
  Bob starts the server again (skill.md documents this).
