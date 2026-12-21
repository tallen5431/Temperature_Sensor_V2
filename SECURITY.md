# Security

Setpoint is a **local-first, LAN-only** appliance: the hub runs on the customer's own PC and
talks only to probes on the local network. There is no cloud service and no internet exposure by
default. The threat model below assumes an attacker who is **another device/user on the same LAN**
(the hub is not meant to be port-forwarded to the internet — don't do that).

## What is protected

- **Device token** gates every mutating API endpoint (`POST /api/ingest`, `/api/provision`,
  `POST /api/config`, `/api/ingest_csv`). It is auto-generated on first run (saved to
  `config.json`, or pin your own via `SERVER_TOKEN`) and pushed to probes by the
  provisioner as the `X-Token` header, so plug-and-play works without leaving the API open.
  Token comparison is constant-time.
- **The device token only ever leaves for a LAN address.** The provisioner POSTs the token to
  whatever address discovery reports, and that address originates in an mDNS record any device on
  the network can broadcast. Two gates now stand in front of it: a `_temps-probe._tcp.local.`
  record advertising a host outside `.local` is dropped (RFC 6762 says mDNS answers `.local` and
  nothing else), and the resolved address must be inside a LAN range before the token is sent —
  checked again at the point of sending, because the address is re-resolved every cycle. Without
  the second gate a `.local` name is still enough: a hostile responder, or an ISP resolver with
  wildcard NXDOMAIN hijacking answering a probe name that briefly stopped resolving over mDNS,
  points it anywhere. See `core/netaddr.py`.
- **`/download` is restricted** to the log file and the database backup only (exact-path check),
  resolved against the configured data location.
- **Secrets are recursively redacted** from `GET /api/config` — nested values too (`provision_token`,
  any `password`, `smtp_password`, `webhook_url`) — and are **never seeded into the Settings page**
  (rendered blank, kept on save). `/api/diagnostics` reports notification channels as on/off only and
  never includes hosts, URLs, passwords, or tokens.
- **Ingest is validated**: POST-only (`GET /api/ingest` returns 405), finite/in-range temperatures,
  `probe_id` constrained to `^[A-Za-z0-9_-]{1,32}$`, spreadsheet formula-injection escaped, body
  size capped.
- **Tamper-evident audit trail** (`logs/audit.log`) hash-chains config changes and data exports;
  its integrity is verifiable at `GET /api/audit/verify`.
- **Optional dashboard login** (`ui_auth`) adds HTTP Basic auth to the dashboard and **every**
  `/download/*` route — the CSV/Excel exports *and* `/download/backup.db`, which is a full SQLite
  snapshot of every reading — for shared office/lab LANs, off by default. Switch it on under
  **Settings → Reliability & access** (takes effect immediately, no restart), in `config.json`, or
  with `UI_USERNAME`/`UI_PASSWORD`, which override both. Only the operational endpoints below are
  exempt.
- **Login throttling:** ten wrong passwords from one client inside 15 minutes lock that client out
  of the dashboard for 15 minutes (HTTP 429, `Retry-After`), even with the right password. A request
  with no credentials (a browser asking for the prompt) is not counted. Keyed by client address, so
  behind a tunnel or reverse proxy every visitor shares one lockout — put an authenticating proxy
  in front instead of exposing the hub directly (`docs/MULTI_SITE.md`).

## Operational endpoints (unauthenticated by design)

`/metrics`, `/api/probes`, `/api/health`, and `/api/diagnostics` return non-secret **operational
data** (probe IDs, temperatures/humidity, online status, hub version, retention, channel on/off)
and stay open even when `ui_auth` is on, so Prometheus can scrape and support tools can read a
health snapshot. They expose no secrets, but don't reach the hub from untrusted networks.

## Known limitations & hardening roadmap

These are deliberate trade-offs or items slated for the next firmware revision. They are LAN-local
and medium severity, but a maker shipping to customers should plan to address the firmware ones.

1. **Dashboard is open on the LAN by default.** The read-only dashboard (and the operational
   endpoints above) are reachable by any device on the network unless `ui_auth` is enabled. On a
   shared/office LAN, **turn on `ui_auth`** (Settings → Reliability & access, which flags "No login"
   on its header until you do). The login is HTTP Basic over plain HTTP, so it keeps out casual
   access on a LAN but is not protection against someone sniffing that LAN, and the hub must not be
   port-forwarded to the internet — use Tailscale or Cloudflare Access for remote viewing
   (`docs/USER_MANUAL.md` §13). Recipient emails
   and the SMTP host/user entered in Settings are visible to anyone who can open the dashboard —
   gate it with `ui_auth`.

2. **Probe setup SoftAP is open (firmware) — an intentional usability trade-off.** On first boot the
   probe brings up a **per-unit-unique but OPEN** setup network (SSID == the probe id) and serves the
   WiFiManager captive portal at `192.168.4.1`. It is open (no password) so setup is one-tap; the AP
   only exists during first-time provisioning and disappears once the probe joins the home Wi-Fi. The
   residual risk is narrow: during that one-time setup window the portal transmits the home Wi-Fi
   credentials over plain HTTP, so someone within RF range at that exact moment could observe them —
   do first setup away from untrusted RF. This is the same posture as most consumer IoT. **For a
   higher-security deployment**, the firmware can be built to bring up a **per-unit random WPA2** setup
   AP instead (printed on the `[label]` serial line for the unit label) — the code for this is in the
   project history; reintroduce it if you sell into an environment that requires it.

3. **Probe `/provision` is unauthenticated by default (firmware).** To keep zero-touch plug-and-play
   working, the probe accepts `/provision` (which sets its ingest `server_url`) without a secret
   unless one is stored. This means any LAN device can repoint a probe's readings. This is the same
   trust boundary as discovery itself (any LAN host can act as a hub). **There is currently no way to
   lock this down on the probe** — a per-device provision secret (`X-Provision-Secret`) is a reserved,
   unimplemented idea, not a setting you can switch on, so treat probe placement on a trusted network
   as the control. Since firmware 2.9.6 a **web page** can no longer do it from the
   user's browser: `/provision` accepts only `Content-Type: application/json` and sends no
   CORS headers, so a cross-origin page can neither post a text/plain body (which needs no
   preflight) nor pass the preflight a JSON body needs. Before 2.9.6 any site visited
   from the LAN could repoint a probe. Note the probe's HTTP surface
   is small (`GET /`, `/whoami`, `/status`; `POST /provision`); Wi-Fi credentials are entered only
   through the WiFiManager captive portal, which runs during SoftAP setup, not in station mode.

## Deploying safely

- **Keep it on a trusted network.** Treat dashboard access as equivalent to LAN access. Do not
  port-forward the hub to the public internet.
- **Enable `ui_auth`** on any shared or multi-tenant LAN.
- **Pin `SERVER_TOKEN`** if you want a known token rather than the auto-generated one; the
  auto-provisioner distributes it to probes for you.
- **Secrets stay local.** Notification passwords, tokens, and webhook URLs live only in
  `config.json` next to the app, and are redacted from every API response.

## Reporting a vulnerability

Please report security issues privately rather than opening a public issue. Use GitHub's
**Report a vulnerability** (Security → Advisories) on this repository, or email
`support@datumlaboratories.com` with `SECURITY` in the subject line. We aim to acknowledge
within a few business days and will keep you updated on a fix.

When reporting, include the hub version (see the **Diagnostics** page or `GET /api/diagnostics` /
`GET /api/health` → `version`), the firmware version, and steps to reproduce.

## Supported versions

Fixes land on the latest release. Please upgrade to the newest hub and firmware before reporting,
in case the issue is already resolved (see `CHANGELOG.md`).
