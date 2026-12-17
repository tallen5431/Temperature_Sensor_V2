// Cloudflare Pages Function — free trial (loaner pilot) requests
// Route: /api/trial  (POST to request, GET ?token= to export)
//
// A business asks to try Setpoint on its own coolers, freezers or rooms. Units
// on a pilot are LOANED, never sold: assembled units can't be sold or leased
// until the FCC Part 15B SDoC is done (site/README.md, rule 1).
//
// Unlike /api/contact, every request is also EMAILED to the owner. A lead that
// only lands in KV waits until someone remembers to export it, and the quote
// form already lost a customer for five weeks that way.
//   - KV binding `WAITLIST` (records under "trial:"), export token `WAITLIST_TOKEN`.
//   - Email: RESEND_API_KEY, to TRIAL_NOTIFY_TO || QUOTE_NOTIFY_TO.

import { json, clip, timingSafeEqual, isAllowedOrigin, allowedHostsFor,
         exportRecords, fitsMetadata, sendEmail, escapeHtml } from "./_shared.js";

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const THROTTLE_SEC = 60;
export const USES = ["walk-in", "freezer", "fridge", "server-room", "lab", "pharmacy", "greenhouse", "other"];
export const SOURCES = ["search", "referral", "visit", "email", "social", "supplier", "other"];
const FIELDS = ["business", "name", "email", "phone", "use", "units", "location", "source", "message", "hp_field"];

export async function onRequestPost({ request, env }) {
  if (!isAllowedOrigin(request, allowedHostsFor(request, env))) {
    return json({ ok: false, error: "forbidden_origin" }, 403);
  }

  let data = {};
  try {
    const ct = request.headers.get("content-type") || "";
    if (ct.indexOf("application/json") !== -1) {
      data = await request.json();
    } else {
      const form = await request.formData();
      for (const f of FIELDS) data[f] = form.get(f);
    }
  } catch (e) {
    return json({ ok: false, error: "bad_request" }, 400);
  }

  // Honeypot: a field real visitors never see. Report success so bots move on.
  if (clip(data.hp_field, 200)) return json({ ok: true, stored: true });

  const rec = {
    business: clip(data.business, 160),
    name: clip(data.name, 120),
    email: clip(data.email, 254),
    phone: clip(data.phone, 40),
    use: USES.includes(clip(data.use, 20)) ? clip(data.use, 20) : "other",
    units: clip(data.units, 20),
    location: clip(data.location, 120),
    // How they found you: the one number that says which outreach works.
    source: SOURCES.includes(clip(data.source, 20)) ? clip(data.source, 20) : "",
    message: clip(data.message, 2000),
  };
  if (!rec.business) return json({ ok: false, error: "missing_business" }, 422);
  if (!EMAIL_RE.test(rec.email)) return json({ ok: false, error: "invalid_email" }, 422);

  let stored = false;
  if (env.WAITLIST) {
    try {
      // Throttle per sender, before any write: a flood costs reads, not the
      // 1,000/day free write quota (same reasoning as contact.js).
      const throttleKey = "rl:trial:" + rec.email.toLowerCase();
      if (await env.WAITLIST.get(throttleKey)) {
        return json({ ok: false, error: "too_many_requests" }, 429);
      }
      const ts = new Date().toISOString();
      const id = crypto.randomUUID();
      const full = { ...rec, ts, ref: clip(request.headers.get("referer") || "", 300),
                     country: (request.cf && request.cf.country) || "" };
      await env.WAITLIST.put(`trial:${ts}:${id}`, JSON.stringify(full),
                             { metadata: fitsMetadata(full) });
      await env.WAITLIST.put(throttleKey, "1", { expirationTtl: THROTTLE_SEC });
      stored = true;
    } catch (e) {
      console.error("trial: store failed", e);
    }
  } else {
    console.warn("trial: KV binding 'WAITLIST' is not bound; not stored");
  }

  const rows = [["Business", rec.business], ["Name", rec.name], ["Email", rec.email],
                ["Phone", rec.phone], ["Monitoring", rec.use], ["Units", rec.units],
                ["Location", rec.location], ["Heard via", rec.source], ["Notes", rec.message]]
    .filter(([, v]) => v)
    .map(([k, v]) => `<tr><td style="padding:4px 12px 4px 0;color:#666">${k}</td><td>${escapeHtml(v)}</td></tr>`)
    .join("");
  const emailed = await sendEmail(env, {
    to: env.TRIAL_NOTIFY_TO || env.QUOTE_NOTIFY_TO,
    subject: `Trial request — ${rec.business}${rec.units ? " (" + rec.units + " units)" : ""}`,
    html: `<p>New free-trial request from the website. Reply to this email to answer them.</p><table>${rows}</table>`,
    replyTo: rec.email,
  });

  // Nowhere to put it at all: tell the visitor so they can email instead of
  // believing a request went through.
  if (!stored && !emailed) return json({ ok: false, error: "unavailable" }, 503);
  return json({ ok: true, stored, emailed });
}

// GET /api/trial?token=…[&cursor=…] → JSON export of trial requests.
export async function onRequestGet({ request, env }) {
  if (!env.WAITLIST_TOKEN) return new Response("Method Not Allowed", { status: 405 });
  const url = new URL(request.url);
  if (!timingSafeEqual(url.searchParams.get("token") || "", env.WAITLIST_TOKEN)) {
    return new Response("Forbidden", { status: 403 });
  }
  if (!env.WAITLIST) return json({ ok: true, count: 0, requests: [] });
  const { records, truncated, cursor } = await exportRecords(
    env, "trial:", { cursor: url.searchParams.get("cursor") || undefined });
  return json({ ok: true, count: records.length, truncated, cursor, requests: records });
}
