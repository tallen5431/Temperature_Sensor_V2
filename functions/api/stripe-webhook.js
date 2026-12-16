// Cloudflare Pages Function — Stripe webhook
// Route: /api/stripe-webhook   POST from Stripe only
//
//   STRIPE_WEBHOOK_SECRET  secret (required) — whsec_… from Stripe → Developers → Webhooks
//   RESEND_API_KEY         secret (recommended) — the order email to you
//   ORDER_NOTIFY_TO        var (recommended; falls back to QUOTE_NOTIFY_TO)
//   WAITLIST               KV  (already bound) — order records + stock counts
//
// Subscribe the endpoint to: checkout.session.completed,
// checkout.session.async_payment_succeeded, invoice.paid.
//
// What it does with them:
//   - a paid kit order  → stores it under `order:<session id>`, counts `stock:<sku>`
//     down, and emails you who bought what and WHERE TO SHIP IT (Stripe's own
//     receipt to you does not lead with the address you need at the post office)
//   - a paid invoice    → emails you that a quote's deposit or balance came in,
//     so a paid job is never sitting in an unread dashboard
//
// Every request must carry Stripe's signature; anything unsigned or stale is
// refused, because this endpoint is what turns "someone POSTed" into "ship a kit".

import { CATALOG } from "./_catalog.js";
import { escapeHtml, fitsMetadata, json, sendEmail, timingSafeEqual } from "./_shared.js";

const TOLERANCE_SEC = 300;   // Stripe's own recommended replay window

async function hmacHex(secret, message) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(message));
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// True when `header` (Stripe-Signature) signs `payload` with `secret` and is fresh.
export async function verifyStripeSignature(payload, header, secret, nowSec) {
  if (!header || !secret) return false;
  const parts = header.split(",").map((p) => p.trim().split("="));
  const t = (parts.find(([k]) => k === "t") || [])[1];
  const v1s = parts.filter(([k]) => k === "v1").map(([, v]) => v);
  if (!t || !v1s.length) return false;
  const now = nowSec === undefined ? Math.floor(Date.now() / 1000) : nowSec;
  if (!/^\d+$/.test(t) || Math.abs(now - Number(t)) > TOLERANCE_SEC) return false;
  const expected = await hmacHex(secret, `${t}.${payload}`);
  return v1s.some((v) => timingSafeEqual(v, expected));
}

const money = (cents, cur) =>
  (cents / 100).toLocaleString("en-US", { style: "currency", currency: (cur || "usd").toUpperCase() });

function shippingOf(session) {
  // Newer API versions moved it under collected_information.
  const s = (session.collected_information && session.collected_information.shipping_details)
    || session.shipping_details || {};
  return { name: s.name || "", address: s.address || {} };
}

function orderRecord(session) {
  const cd = session.customer_details || {};
  const ship = shippingOf(session);
  const md = session.metadata || {};
  return {
    ts: new Date((session.created || Math.floor(Date.now() / 1000)) * 1000).toISOString(),
    session: session.id,
    sku: md.sku || "",
    quantity: parseInt(md.quantity || "1", 10),
    tier: md.tier || "regular",
    email: cd.email || "",
    name: cd.name || ship.name || "",
    phone: cd.phone || "",
    ship_to: ship.name || cd.name || "",
    address: ship.address,
    total: session.amount_total,
    currency: session.currency || "usd",
    status: "paid",
  };
}

function orderEmail(o) {
  const item = CATALOG[o.sku];
  const a = o.address || {};
  const lines = [o.ship_to, a.line1, a.line2, [a.city, a.state, a.postal_code].filter(Boolean).join(" "),
                 a.country].filter(Boolean);
  return {
    subject: `New order — ${o.quantity} × ${item ? item.name : o.sku}` +
      `${o.tier === "founding" ? " (founding)" : ""} (${money(o.total, o.currency)})`,
    html:
      '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;line-height:1.6">' +
      `<h2 style="margin:0 0 12px">${escapeHtml(o.quantity)} × ${escapeHtml(item ? item.name : o.sku)}</h2>` +
      `<p style="margin:0 0 4px"><b>Paid:</b> ${escapeHtml(money(o.total, o.currency))}</p>` +
      `<p style="margin:0 0 12px"><b>Buyer:</b> ${escapeHtml(o.name)} · ${escapeHtml(o.email)}` +
      (o.phone ? ` · ${escapeHtml(o.phone)}` : "") + "</p>" +
      '<div style="background:#f5f6f4;border-left:3px solid #0E94AB;padding:12px 16px">' +
      "<b>Ship to</b><br>" + lines.map(escapeHtml).join("<br>") + "</div>" +
      `<p style="color:#666;font-size:13px">Stripe session ${escapeHtml(o.session)}. ` +
      "Reply to this email to reach the buyer.</p></div>",
    replyTo: o.email || undefined,
  };
}

async function handlePaidSession(env, session) {
  if (session.payment_status !== "paid") return "not_paid_yet";
  const key = "order:" + session.id;
  if (env.WAITLIST && await env.WAITLIST.get(key)) return "duplicate";   // Stripe retries
  const o = orderRecord(session);
  if (env.WAITLIST) {
    await env.WAITLIST.put(key, JSON.stringify(o), { metadata: fitsMetadata(o) });
    const raw = await env.WAITLIST.get("stock:" + o.sku);
    if (raw !== null && raw !== undefined && raw !== "") {
      // Not atomic — two sales in the same second can both read the old count.
      // At hand-built-batch volumes that is a one-kit error, caught when packing.
      const left = parseInt(raw, 10) - o.quantity;
      await env.WAITLIST.put("stock:" + o.sku, String(left));
    }
    if (o.tier === "founding") {
      // Ends the launch offer on its own once its units are sold (checkout.js
      // foundingLeft). Same non-atomic caveat as stock: at worst one extra kit.
      const key = `sold:${o.sku}:founding`;
      const sold = parseInt((await env.WAITLIST.get(key)) || "0", 10) || 0;
      await env.WAITLIST.put(key, String(sold + o.quantity));
    }
  }
  const mail = orderEmail(o);
  await sendEmail(env, { to: env.ORDER_NOTIFY_TO || env.QUOTE_NOTIFY_TO, ...mail });
  return "recorded";
}

async function handlePaidInvoice(env, inv) {
  const key = "invoice:" + inv.id;
  if (env.WAITLIST && await env.WAITLIST.get(key)) return "duplicate";
  if (env.WAITLIST) {
    await env.WAITLIST.put(key, "1", { expirationTtl: 60 * 60 * 24 * 90 });
  }
  const who = inv.customer_name || inv.customer_email || "a customer";
  await sendEmail(env, {
    to: env.ORDER_NOTIFY_TO || env.QUOTE_NOTIFY_TO,
    subject: `Invoice paid — ${money(inv.amount_paid, inv.currency)} from ${who}`,
    html:
      '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;line-height:1.6">' +
      `<p><b>${escapeHtml(who)}</b> paid invoice ${escapeHtml(inv.number || inv.id)}: ` +
      `<b>${escapeHtml(money(inv.amount_paid, inv.currency))}</b>.</p>` +
      (inv.description ? `<p>${escapeHtml(inv.description)}</p>` : "") +
      (inv.hosted_invoice_url ? `<p><a href="${escapeHtml(inv.hosted_invoice_url)}">View the invoice</a></p>` : "") +
      "</div>",
    replyTo: inv.customer_email || undefined,
  });
  return "notified";
}

export async function onRequestPost({ request, env }) {
  const payload = await request.text();       // the RAW body: the signature covers these bytes
  const ok = await verifyStripeSignature(payload, request.headers.get("stripe-signature"),
                                         env.STRIPE_WEBHOOK_SECRET);
  if (!ok) return json({ ok: false, error: "bad_signature" }, 400);

  let event;
  try { event = JSON.parse(payload); } catch (e) { return json({ ok: false, error: "bad_json" }, 400); }
  const obj = event.data && event.data.object;
  let result = "ignored";
  try {
    if (event.type === "checkout.session.completed" ||
        event.type === "checkout.session.async_payment_succeeded") {
      result = await handlePaidSession(env, obj);
    } else if (event.type === "invoice.paid") {
      result = await handlePaidInvoice(env, obj);
    }
  } catch (e) {
    // A 500 makes Stripe retry, which is what we want if KV hiccuped.
    console.error("stripe-webhook: handling failed", event.type, e);
    return json({ ok: false, error: "handler_failed" }, 500);
  }
  return json({ ok: true, result });
}
