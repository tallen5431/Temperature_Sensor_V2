// Cloudflare Pages Function — start a Stripe Checkout for a catalog product
// Route: /api/checkout   POST { sku, quantity } → { url }
//                        GET ?sku=…   → public price + availability (the pages read this)
//                        GET ?token=… → order export
//
//   STRIPE_SECRET_KEY  secret (required)  — sk_live_… (or sk_test_… while testing)
//   STRIPE_AUTOMATIC_TAX var (optional)   — "1" once Stripe Tax is set up in the dashboard
//   WAITLIST           KV  (already bound) — optional stock counts + the order records
//   WAITLIST_TOKEN     secret (optional)   — gates the GET export, as on the other forms
//
// The price, the product name and the shipping charge all come from _catalog.js
// on the server. The browser only says WHICH product and HOW MANY, so editing the
// page cannot change what anyone pays.
//
// Stock: put a number under the KV key `stock:<sku>` (e.g. `stock:diy-kit` = 25)
// and checkout refuses once it reaches zero; stripe-webhook.js counts sales down.
// No key = no limit. Setup steps are in site/README.md.

import { CATALOG, priceFor, shippingFor } from "./_catalog.js";
import { allowedHostsFor, exportRecords, isAllowedOrigin, json, timingSafeEqual }
  from "./_shared.js";
import { addHold, heldUnits, SESSION_TTL_SEC } from "./_holds.js";

const RATE_LIMIT = 10;                      // checkout starts per IP per minute

// Stripe's API takes form encoding with bracketed keys:
// {line_items:[{quantity:1}]} → line_items[0][quantity]=1
export function stripeForm(obj, prefix, out) {
  out = out || new URLSearchParams();
  for (const [k, v] of Object.entries(obj)) {
    if (v === undefined || v === null) continue;
    const key = prefix ? `${prefix}[${k}]` : k;
    if (Array.isArray(v)) {
      v.forEach((item, i) => {
        if (item !== null && typeof item === "object") stripeForm(item, `${key}[${i}]`, out);
        else out.append(`${key}[${i}]`, String(item));
      });
    } else if (typeof v === "object") {
      stripeForm(v, key, out);
    } else {
      out.append(key, String(v));
    }
  }
  return out;
}

// The Checkout Session for `qty` of `item`, as Stripe wants it.
export function sessionParams(sku, item, qty, origin, env, price, expiresAt) {
  const ship = item.shipping;
  const p = price || { unit_amount: item.unit_amount, tier: "regular" };
  return {
    mode: "payment",
    // Short-lived, so a held unit (see _holds.js) and a founding price are not
    // kept for Stripe's default 24 hours by someone who wandered off.
    ...(expiresAt ? { expires_at: expiresAt } : {}),
    line_items: [{
      quantity: qty,
      price_data: {
        currency: "usd",
        unit_amount: p.unit_amount,
        product_data: {
          name: item.name + (p.tier === "founding" ? " — founding batch" : ""),
          description: item.description,
          ...(item.image ? { images: [origin + item.image] } : {}),
        },
        ...(env.STRIPE_AUTOMATIC_TAX === "1" ? { tax_behavior: "exclusive" } : {}),
      },
    }],
    shipping_address_collection: { allowed_countries: ["US"] },
    shipping_options: [{
      shipping_rate_data: {
        type: "fixed_amount",
        display_name: ship.label,
        fixed_amount: { amount: shippingFor(item, qty), currency: "usd" },
        delivery_estimate: {
          minimum: { unit: "business_day", value: ship.min_days },
          maximum: { unit: "business_day", value: ship.max_days },
        },
        ...(env.STRIPE_AUTOMATIC_TAX === "1" ? { tax_behavior: "exclusive" } : {}),
      },
    }],
    phone_number_collection: { enabled: true },
    ...(env.STRIPE_AUTOMATIC_TAX === "1" ? { automatic_tax: { enabled: true } } : {}),
    // The webhook reads these back to know what was bought.
    metadata: { sku: sku, quantity: String(qty), tier: p.tier },
    payment_intent_data: { metadata: { sku: sku, quantity: String(qty), tier: p.tier } },
    success_url: origin + "/order-complete?session={CHECKOUT_SESSION_ID}",
    cancel_url: origin + "/buy?sku=" + encodeURIComponent(sku) + "&cancelled=1",
  };
}

async function rateLimited(env, ip) {
  if (!env.WAITLIST || !ip) return false;
  const key = "rl:checkout:" + ip;
  try {
    const n = parseInt((await env.WAITLIST.get(key)) || "0", 10);
    if (n >= RATE_LIMIT) return true;
    await env.WAITLIST.put(key, String(n + 1), { expirationTtl: 60 });
  } catch (e) {
    console.error("checkout: rate limiter unavailable", e);
  }
  return false;
}

// Units left after open checkouts' holds, or null when the product has no
// stock count set. `held` may be passed in to save a KV read.
export async function stockLeft(env, sku, held) {
  if (!env.WAITLIST) return null;
  const raw = await env.WAITLIST.get("stock:" + sku);
  if (raw === null || raw === undefined || raw === "") return null;
  const n = parseInt(raw, 10);
  if (!Number.isFinite(n)) return null;
  const h = held || await heldUnits(env, sku);
  return n - h.all;
}

// Founding-price units neither sold nor held, or null when they are not being counted.
export async function foundingLeft(env, sku, item, held) {
  if (!item.founding || !env.WAITLIST) return null;
  const sold = parseInt((await env.WAITLIST.get(`sold:${sku}:founding`)) || "0", 10);
  const h = held || await heldUnits(env, sku);
  return Math.max(0, item.founding.units - (Number.isFinite(sold) ? sold : 0) - h.founding);
}

// POST /api/checkout  { sku, quantity }
export async function onRequestPost({ request, env }) {
  if (!isAllowedOrigin(request, allowedHostsFor(request, env))) {
    return json({ ok: false, error: "forbidden_origin" }, 403);
  }
  let data;
  try { data = await request.json(); } catch (e) { return json({ ok: false, error: "bad_request" }, 400); }

  const sku = String((data && data.sku) || "");
  const item = Object.prototype.hasOwnProperty.call(CATALOG, sku) ? CATALOG[sku] : null;
  if (!item) return json({ ok: false, error: "unknown_product" }, 404);
  if (!item.available) {
    return json({ ok: false, error: "not_for_sale", message: item.unavailable_reason || "" }, 409);
  }
  // Absent means one; anything present is validated as given. `quantity || 1`
  // would turn an explicit 0 into a one-kit order.
  const rawQty = data && data.quantity !== undefined && data.quantity !== null ? data.quantity : 1;
  const qty = Number(rawQty);
  if (!Number.isInteger(qty) || qty < 1 || qty > item.max_qty) {
    return json({ ok: false, error: "bad_quantity", max: item.max_qty }, 422);
  }
  if (!env.STRIPE_SECRET_KEY) {
    console.error("checkout: STRIPE_SECRET_KEY is not set");
    return json({ ok: false, error: "checkout_unavailable" }, 503);
  }
  if (await rateLimited(env, request.headers.get("cf-connecting-ip"))) {
    return json({ ok: false, error: "too_many_requests" }, 429);
  }
  const held = await heldUnits(env, sku);
  const left = await stockLeft(env, sku, held);
  if (left !== null && left < qty) {
    return json({ ok: false, error: left <= 0 ? "sold_out" : "not_enough_stock", left: Math.max(0, left) }, 409);
  }

  const price = priceFor(item, qty, await foundingLeft(env, sku, item, held));
  const origin = new URL(request.url).origin;
  const expiresAt = Math.floor(Date.now() / 1000) + SESSION_TTL_SEC;
  let res;
  try {
    res = await fetch("https://api.stripe.com/v1/checkout/sessions", {
      method: "POST",
      headers: { authorization: "Bearer " + env.STRIPE_SECRET_KEY,
                 "content-type": "application/x-www-form-urlencoded" },
      body: stripeForm(sessionParams(sku, item, qty, origin, env, price, expiresAt)).toString(),
    });
  } catch (e) {
    console.error("checkout: Stripe unreachable", e);
    return json({ ok: false, error: "checkout_unavailable" }, 502);
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok || !body.url) {
    // Stripe's message names the bad parameter; log it, never show it to a buyer.
    console.error("checkout: Stripe refused", res.status, JSON.stringify(body.error || body));
    return json({ ok: false, error: "checkout_unavailable" }, 502);
  }
  try {
    await addHold(env, sku, body.id, qty, price.tier === "founding", expiresAt + 120);
  } catch (e) {
    console.error("checkout: could not record hold", e);   // sell anyway; holds are a guard
  }
  return json({ ok: true, url: body.url });
}

// What a page may show about a product: prices, offer and stock, never orders.
export async function productInfo(env, sku) {
  const item = Object.prototype.hasOwnProperty.call(CATALOG, sku) ? CATALOG[sku] : null;
  if (!item) return null;
  const held = item.available ? await heldUnits(env, sku) : { all: 0, founding: 0 };
  const left = await foundingLeft(env, sku, item, held);
  const stock = await stockLeft(env, sku, held);
  return {
    ok: true, sku: sku, name: item.name,
    available: Boolean(item.available) && (stock === null || stock > 0),
    for_sale: Boolean(item.available),
    unavailable_reason: item.available ? "" : (item.unavailable_reason || ""),
    sold_out: Boolean(item.available) && stock !== null && stock <= 0,
    unit_amount: item.unit_amount,
    founding: item.founding && left !== null && left > 0
      ? { unit_amount: item.founding.unit_amount, left: left, of: item.founding.units } : null,
    volume: item.volume || null,
    shipping: { first: item.shipping.first, each_additional: item.shipping.each_additional },
    max_qty: item.max_qty,
  };
}

// GET /api/checkout?sku=…  → productInfo (public; short browser cache)
// GET /api/checkout?token=…[&cursor=…] → recorded orders, newest first.
export async function onRequestGet({ request, env }) {
  const url = new URL(request.url);
  const sku = url.searchParams.get("sku");
  if (sku !== null && !url.searchParams.has("token")) {
    const info = await productInfo(env, sku);
    if (!info) return json({ ok: false, error: "unknown_product" }, 404);
    const res = json(info);
    res.headers.set("cache-control", "public, max-age=30");
    return res;
  }
  if (!env.WAITLIST_TOKEN) return new Response("Method Not Allowed", { status: 405 });
  if (!timingSafeEqual(url.searchParams.get("token") || "", env.WAITLIST_TOKEN)) {
    return new Response("Forbidden", { status: 403 });
  }
  if (!env.WAITLIST) return json({ ok: true, count: 0, orders: [] });
  const { records, truncated, cursor } = await exportRecords(
    env, "order:", { cursor: url.searchParams.get("cursor") || undefined });
  return json({ ok: true, count: records.length, truncated, cursor, orders: records });
}
