// Cloudflare Pages Function — Stripe webhook
// Route: /api/stripe-webhook   POST from Stripe only
//
//   STRIPE_WEBHOOK_SECRET  secret (required) — whsec_… from Stripe → Developers → Webhooks
//   RESEND_API_KEY         secret (recommended) — the order email to you
//   ORDER_NOTIFY_TO        var (recommended; falls back to QUOTE_NOTIFY_TO)
//   WAITLIST               KV  (already bound) — order records + stock counts
//
// Subscribe the endpoint to: checkout.session.completed,
// checkout.session.async_payment_succeeded, checkout.session.expired,
// charge.refunded, invoice.paid.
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
import { releaseHold } from "./_holds.js";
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

const isCatalogSku = (sku) => Object.prototype.hasOwnProperty.call(CATALOG, sku);

function orderRecord(session) {
  const cd = session.customer_details || {};
  const ship = shippingOf(session);
  const md = session.metadata || {};
  return {
    test: session.livemode === false,
    payment_intent: typeof session.payment_intent === "string" ? session.payment_intent : "",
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
  const item = isCatalogSku(o.sku) ? CATALOG[o.sku] : null;
  const a = o.address || {};
  const lines = [o.ship_to, a.line1, a.line2, [a.city, a.state, a.postal_code].filter(Boolean).join(" "),
                 a.country].filter(Boolean);
  // A session that didn't come from /buy (a Stripe Payment Link sent by email,
  // say) carries no catalog SKU: say so instead of "1 ×  ($121.00)".
  const what = item ? `${o.quantity} × ${item.name}` : "Payment Link or other checkout";
  return {
    subject: `${o.test ? "[TEST] " : ""}${item ? "New order" : "Payment received"} — ${what}` +
      `${o.tier === "founding" ? " (founding)" : ""} (${money(o.total, o.currency)})`,
    html:
      '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;line-height:1.6">' +
      (o.test ? '<p style="color:#b45309"><b>Stripe test mode:</b> not a real order. Stock and the founding count were not changed.</p>' : "") +
      `<h2 style="margin:0 0 12px">${escapeHtml(what)}</h2>` +
      (item ? "" : '<p style="margin:0 0 8px">Not from the /buy page, so stock and the founding count were not changed. Check the Stripe dashboard for what was bought.</p>') +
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

// KV key for an order. Test-mode orders live apart so they never appear in the
// order export or touch the real counts.
const orderKey = (session) => (session.livemode === false ? "testorder:" : "order:") + session.id;

async function addCount(env, key, delta) {
  const raw = await env.WAITLIST.get(key);
  if (raw === null || raw === undefined || raw === "") return false;
  await env.WAITLIST.put(key, String((parseInt(raw, 10) || 0) + delta));
  return true;
}

// Each step records that it ran, and the record is re-saved after each one, so
// a KV or email failure part-way makes Stripe retry ONLY the steps still owed.
// (Writing a "done" marker first, as before, turned any later failure into a
// retry that answered "duplicate": stock, founding count and email all lost.)
async function handlePaidSession(env, session) {
  if (session.payment_status !== "paid") return "not_paid_yet";
  if (session.mode && session.mode !== "payment") return "ignored";
  const key = orderKey(session);
  const save = async (o) => {
    if (env.WAITLIST) await env.WAITLIST.put(key, JSON.stringify(o), { metadata: fitsMetadata(o) });
  };
  let o = null;
  if (env.WAITLIST) {
    const prev = await env.WAITLIST.get(key);
    if (prev) { try { o = JSON.parse(prev); } catch (e) { o = null; } }
  }
  if (o && o.done) return "duplicate";                                  // Stripe retries
  if (!o) { o = orderRecord(session); await save(o); }

  if (!o.counted) {
    if (env.WAITLIST && isCatalogSku(o.sku)) {
      if (!o.test) {
        // Not atomic (KV has no transactions); at hand-built volumes a
        // simultaneous sale is a one-kit error, caught when packing.
        await addCount(env, "stock:" + o.sku, -o.quantity);
        if (o.tier === "founding") {
          const k = `sold:${o.sku}:founding`;
          const sold = parseInt((await env.WAITLIST.get(k)) || "0", 10) || 0;
          await env.WAITLIST.put(k, String(sold + o.quantity));
        }
      }
      await releaseHold(env, o.sku, o.session);   // sold now, no longer just held
    }
    if (env.WAITLIST && o.payment_intent) {
      await env.WAITLIST.put("pi:" + o.payment_intent, key);   // for refunds
    }
    o.counted = true;
    await save(o);
  }

  if (!o.emailed) {
    const to = env.ORDER_NOTIFY_TO || env.QUOTE_NOTIFY_TO;
    if (env.RESEND_API_KEY && to) {
      const sent = await sendEmail(env, { to, ...orderEmail(o) });
      // Email is how you learn there's something to ship. If it failed, fail
      // the webhook so Stripe retries it (up to 3 days), rather than answer 200
      // and leave the order sitting unseen in KV.
      if (!sent) throw new Error("order email failed");
    }
    o.emailed = true;
  }
  o.done = true;
  await save(o);
  return "recorded";
}

async function handleExpiredSession(env, session) {
  const sku = (session.metadata || {}).sku || "";
  if (isCatalogSku(sku)) await releaseHold(env, sku, session.id);
  return "released";
}

// A FULL refund gives the units back to stock and the founding batch, and marks
// the order refunded. Partial refunds only notify: what came back is unclear.
async function handleRefund(env, charge) {
  if (!env.WAITLIST || !charge.payment_intent) return "ignored";
  const pi = typeof charge.payment_intent === "string" ? charge.payment_intent : charge.payment_intent.id;
  const key = await env.WAITLIST.get("pi:" + pi);
  if (!key) return "unknown_order";
  let o;
  try { o = JSON.parse((await env.WAITLIST.get(key)) || "null"); } catch (e) { o = null; }
  if (!o) return "unknown_order";
  const full = charge.refunded === true || charge.amount_refunded >= charge.amount;
  if (full && o.status !== "refunded") {
    if (o.counted && !o.test && isCatalogSku(o.sku)) {
      await addCount(env, "stock:" + o.sku, o.quantity);
      if (o.tier === "founding") {
        const k = `sold:${o.sku}:founding`;
        const sold = parseInt((await env.WAITLIST.get(k)) || "0", 10) || 0;
        await env.WAITLIST.put(k, String(Math.max(0, sold - o.quantity)));
      }
    }
    o.status = "refunded";
    await env.WAITLIST.put(key, JSON.stringify(o), { metadata: fitsMetadata(o) });
  } else if (!full) {
    if (o.refunded_cents === charge.amount_refunded) return "duplicate";
    o.refunded_cents = charge.amount_refunded;
    o.status = "partly_refunded";
    await env.WAITLIST.put(key, JSON.stringify(o), { metadata: fitsMetadata(o) });
  } else {
    return "duplicate";
  }
  await sendEmail(env, {
    to: env.ORDER_NOTIFY_TO || env.QUOTE_NOTIFY_TO,
    subject: `${o.test ? "[TEST] " : ""}${full ? "Refunded" : "Partly refunded"} — ${money(charge.amount_refunded, charge.currency)} to ${o.name || o.email || "a buyer"}`,
    html: `<p>${full ? "Full refund; the units are back in the stock and founding counts. Don't ship this order." : "Partial refund; counts unchanged."}</p>` +
      `<p>Order ${escapeHtml(o.session)} · ${escapeHtml(o.email)}</p>`,
  });
  return full ? "refunded" : "partly_refunded";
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
      result = await handlePaidSession(env, { livemode: event.livemode, ...obj });
    } else if (event.type === "checkout.session.expired") {
      result = await handleExpiredSession(env, obj);
    } else if (event.type === "charge.refunded") {
      result = await handleRefund(env, obj);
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
