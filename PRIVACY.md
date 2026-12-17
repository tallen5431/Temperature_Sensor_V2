# Privacy

_Last updated: 2026_

**Short version: Setpoint does not collect your data. There is no cloud, no
account, and no telemetry. Your temperature readings stay on your own PC.**

> **Scope:** this covers the Setpoint software and devices. Buying from, or contacting us
> through, datumlaboratories.com (orders, quotes, trial requests, the waitlist) is covered
> by the website privacy section: <https://datumlaboratories.com/policies#privacy>.

## What Setpoint is

Setpoint is a local-first temperature-monitoring appliance. It runs as a small
app on your own Windows or Linux computer. Wireless Setpoint sensors on your
own network send their readings to it, and you view everything in your web
browser at `http://localhost:8088`. Nothing is hosted by us, and there is
nothing to sign up for.

## What we collect: nothing

- **No account.** You never create a login, and you never give us your name,
  email, or payment details to run the software.
- **No cloud.** Setpoint does not upload your readings anywhere. There is no
  Setpoint server to receive them.
- **No telemetry.** The software does not phone home. It does not send usage
  statistics, crash reports, analytics, device fingerprints, or "check for
  updates" pings to us or to anyone else.

## Where your data lives

Everything Setpoint stores stays on the computer you run it on:

- **`temperature_log.csv`** — your temperature history. Columns are
  `timestamp,temperature_c,temperature_f,probe_id`. This is a plain text file
  you can open in Excel, Google Sheets, or any editor. You can back it up,
  move it, or delete it at any time. It is the only file offered for download
  from the dashboard (`/download/temperature_log.csv`).
- **`config.json` / `config.local.json`** — your settings: probe names,
  calibration, alert thresholds, notification settings, and your private device
  token. `config.local.json` holds the token and any secrets (such as an SMTP
  password) and should not be shared.

To erase your data, stop the hub and delete these files. There is no server-side
copy anywhere.

## What talks to what on your network

- **Hub <-> probes only.** The hub discovers Setpoint sensors on your local
  network (mDNS/zeroconf) and receives their readings over plain HTTP on your
  LAN. The hub and probes only ever talk to each other on your own network.
- **A private device token** is generated on first run and shared only with your
  own probes so that no other device can push fake readings to your hub.
- **The dashboard** is served locally at `http://localhost:8088`. If you allow
  it through your firewall on a Private network, other PCs and phones on your
  own network can view it — that is your choice, not a default upload to the
  internet. Viewing it from away (for example over Tailscale) runs through a
  private network you set up; we are not part of that connection.

Setpoint does not need internet access to do its job. It works fully offline.

## Optional features that send data out (all off by default)

Alerts are **off by default**. If you turn them on (in the notifications
settings), and only then, Setpoint will contact the destination **you**
configure — nobody else:

- **Email alerts** are sent through **your own SMTP server** (the `smtp_host`,
  `smtp_user`, etc. that you enter) to the `recipients` you list. The message
  contains only what is needed for the alert: the product/brand name, the probe
  name or ID, the reading that crossed your threshold, the threshold, and a
  timestamp. Your SMTP credentials are used only to send that mail and are
  stored locally in your config.
- **Webhook alerts** send a small JSON payload to the `webhook_url` **you**
  enter (for example your own Slack, Discord, or home-automation endpoint). The
  payload describes the same alert event (probe, reading, threshold, time).

  This includes phone-alert services that take a webhook: **ntfy**, **Pushover**
  and **Discord**. Whichever you pick receives the alert text under its own
  privacy policy.
- **Outside "hub is alive" check-in** (heartbeat). If you enter a check-in URL
  (for example healthchecks.io, or your own Uptime Kuma), the hub requests that
  URL every few minutes so the service can warn you if the hub goes quiet. The
  request carries no readings; the service sees your public IP address and when
  the hub was last alive.
- **Forwarding to another hub** (multi-site). If you point a hub at another
  Setpoint hub, for example one run by head office, it pushes a copy of its
  readings and alert log there. That hub is yours or your organization's, not ours.
- **MQTT publishing**. If you configure an MQTT broker (for example for Home
  Assistant), readings are published to that broker.

We do not see, proxy, or receive any of this. It goes directly from your PC to
the server or URL you chose. If you leave these features off, nothing leaves
your machine.

## Children

Setpoint is a monitoring appliance, not directed at children, and it collects
no personal information from anyone.

## Changes

If this policy changes, the updated version ships with the product. Because
there is no account and no cloud, there is no data for us to retroactively
collect regardless of any change.

## Contact

Questions about privacy? Reach us at **support@datumlaboratories.com**.

Setpoint is made by **Datum Laboratories LLC**, 1304 Cottonwood Court Northwest, Kennesaw,
GA 30152, USA.
