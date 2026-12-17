// Unit tests for the Cloudflare Pages Functions in functions/api/.
//
// These 666 lines run on the public internet and had no test coverage at all.
// There is no JS test runner in this repo and adding one is not worth it for
// three files, so this is a plain Node script: it exits non-zero on failure and
// tests/test_functions_js.py runs it as part of the normal pytest suite.
//
// Node 22 provides Request/Response/URL/TextEncoder/crypto globally, which is
// close enough to the Workers runtime for this code.

import { onRequestPost as waitlistPost, onRequestGet as waitlistGet }
  from "../functions/api/waitlist.js";
import { onRequestPost as contactPost, onRequestGet as contactGet }
  from "../functions/api/contact.js";
import { onRequestPost as quotePost, onRequestGet as quoteGet }
  from "../functions/api/quote.js";
import { timingSafeEqual, isAllowedOrigin, exportRecords, fitsMetadata }
  from "../functions/api/_shared.js";
import { onRequestPost as checkoutPost, onRequestGet as checkoutGet, stripeForm }
  from "../functions/api/checkout.js";
import { onRequestPost as webhookPost, verifyStripeSignature }
  from "../functions/api/stripe-webhook.js";
import { CATALOG, shippingFor, priceFor } from "../functions/api/_catalog.js";
import { onRequestPost as trialPost, onRequestGet as trialGet }
  from "../functions/api/trial.js";

let failures = 0;
function check(name, cond, detail) {
  if (cond) { console.log(`  ok   ${name}`); }
  else { failures++; console.log(`  FAIL ${name}${detail ? " — " + detail : ""}`); }
}
async function eq(name, actual, expected) {
  check(name, actual === expected, `got ${JSON.stringify(actual)}, want ${JSON.stringify(expected)}`);
}

// ── Fakes ──────────────────────────────────────────────────────────────────
class FakeKV {
  constructor() { this.store = new Map(); this.gets = 0; this.puts = 0; this.lists = 0; }
  async get(k) { this.gets++; const e = this.store.get(k); return e ? e.value : null; }
  async put(k, v, opts) {
    this.puts++;
    this.store.set(k, { value: v, metadata: (opts && opts.metadata) || null });
  }
  async list({ prefix, cursor, limit }) {
    this.lists++;
    const all = [...this.store.keys()].filter((k) => k.startsWith(prefix)).sort();
    const start = cursor ? Number(cursor) : 0;         // opaque to callers
    const lim = limit || 1000;
    const slice = all.slice(start, start + lim);
    const end = start + slice.length;
    return {
      keys: slice.map((name) => ({ name, metadata: this.store.get(name).metadata })),
      list_complete: end >= all.length,
      cursor: end >= all.length ? undefined : String(end),
    };
  }
}
const req = (url, { method = "POST", origin = "https://datumlaboratories.com", body, json = true } = {}) => {
  const headers = {};
  if (origin) headers["origin"] = origin;
  if (json && body !== undefined) headers["content-type"] = "application/json";
  return new Request(url, {
    method,
    headers,
    body: body === undefined ? undefined : (json ? JSON.stringify(body) : body),
  });
};
const parse = async (res) => { try { return await res.json(); } catch (e) { return null; } };

// ── timingSafeEqual ────────────────────────────────────────────────────────
console.log("timingSafeEqual");
check("equal strings match", timingSafeEqual("hunter2", "hunter2"));
check("different strings differ", !timingSafeEqual("hunter2", "hunter3"));
check("prefix is not a match", !timingSafeEqual("hunt", "hunter2"));
check("empty vs non-empty differ", !timingSafeEqual("", "x"));
check("null-safe", !timingSafeEqual(null, "x"));
// A multi-byte char must not collapse to the same length as its ASCII count.
check("compares UTF-8 bytes, not code units", !timingSafeEqual("é", "e"));

// ── isAllowedOrigin ────────────────────────────────────────────────────────
console.log("isAllowedOrigin");
const hosts = ["datumlaboratories.com", "abc.datumlaboratories-git.pages.dev"];
check("own origin allowed",
  isAllowedOrigin(new Request("https://x/", { headers: { origin: "https://datumlaboratories.com" } }), hosts));
check("subdomain allowed",
  isAllowedOrigin(new Request("https://x/", { headers: { origin: "https://www.datumlaboratories.com" } }), hosts));
check("preview deploy allowed",
  isAllowedOrigin(new Request("https://x/", { headers: { origin: "https://abc.datumlaboratories-git.pages.dev" } }), hosts));
check("foreign origin rejected",
  !isAllowedOrigin(new Request("https://x/", { headers: { origin: "https://evil.example" } }), hosts));
check("no origin and no referer rejected",
  !isAllowedOrigin(new Request("https://x/"), hosts));
check("referer used when origin absent",
  isAllowedOrigin(new Request("https://x/", { headers: { referer: "https://datumlaboratories.com/services" } }), hosts));
// A host that merely ends with the string must not pass.
check("lookalike host rejected",
  !isAllowedOrigin(new Request("https://x/", { headers: { origin: "https://notdatumlaboratories.com" } }), hosts));

// ── waitlist POST ──────────────────────────────────────────────────────────
console.log("waitlist POST");
{
  const env = { WAITLIST: new FakeKV() };
  let r = await waitlistPost({ request: req("https://datumlaboratories.com/api/waitlist",
    { origin: "https://evil.example", body: { email: "a@b.co" } }), env });
  await eq("foreign origin -> 403", r.status, 403);
  await eq("foreign origin wrote nothing", env.WAITLIST.puts, 0);

  r = await waitlistPost({ request: req("https://datumlaboratories.com/api/waitlist",
    { body: { email: "not-an-email" } }), env });
  await eq("invalid email -> 422", r.status, 422);

  r = await waitlistPost({ request: req("https://datumlaboratories.com/api/waitlist",
    { body: { email: "bot@b.co", hp_field: "AcmeCorp" } }), env });
  await eq("honeypot -> 200", r.status, 200);
  await eq("honeypot stored nothing", env.WAITLIST.puts, 0);

  r = await waitlistPost({ request: req("https://datumlaboratories.com/api/waitlist",
    { body: { email: "real@b.co" } }), env });
  await eq("valid signup -> 200", r.status, 200);
  await eq("valid signup stored", env.WAITLIST.puts, 1);
  const entry = env.WAITLIST.store.get("signup:real@b.co");
  check("record written to metadata (so export needs no get)",
    entry.metadata && entry.metadata.email === "real@b.co");

  const before = env.WAITLIST.puts;
  r = await waitlistPost({ request: req("https://datumlaboratories.com/api/waitlist",
    { body: { email: "REAL@b.co" } }), env });
  check("duplicate is idempotent", (await parse(r)).duplicate === true);
  await eq("duplicate wrote nothing", env.WAITLIST.puts, before);
}

// ── contact POST ───────────────────────────────────────────────────────────
console.log("contact POST");
{
  const env = { WAITLIST: new FakeKV() };
  const good = { email: "a@b.co", message: "hello there", name: "A", service: "Embedded" };
  let r = await contactPost({ request: req("https://datumlaboratories.com/api/contact", { body: good }), env });
  await eq("first inquiry -> 200", r.status, 200);

  r = await contactPost({ request: req("https://datumlaboratories.com/api/contact", { body: good }), env });
  await eq("second inquiry from same email -> 429", r.status, 429);
  const puts = env.WAITLIST.puts;
  await contactPost({ request: req("https://datumlaboratories.com/api/contact", { body: good }), env });
  await eq("throttled attempts cost no writes", env.WAITLIST.puts, puts);

  r = await contactPost({ request: req("https://datumlaboratories.com/api/contact",
    { body: { ...good, email: "c@d.co", hp_field: "x" } }), env });
  check("honeypot accepted but discarded", r.status === 200 && env.WAITLIST.puts === puts);

  r = await contactPost({ request: req("https://datumlaboratories.com/api/contact",
    { body: { email: "e@f.co", message: "" } }), env });
  await eq("empty message -> 422", r.status, 422);
}

// ── export: the subrequest bug this whole change exists for ───────────────
console.log("export");
{
  // 300 modern records, all carrying metadata. The old handler issued one get()
  // per key and died at the 50-subrequest cap; this must read them all.
  const kv = new FakeKV();
  for (let i = 0; i < 300; i++) {
    const rec = { email: `u${i}@b.co`, ts: `2026-08-04T00:00:${String(i % 60).padStart(2, "0")}Z` };
    await kv.put(`signup:u${i}@b.co`, JSON.stringify(rec), { metadata: rec });
  }
  kv.gets = 0; kv.lists = 0;
  const out = await exportRecords({ WAITLIST: kv }, "signup:", {});
  await eq("all 300 metadata records returned", out.records.length, 300);
  await eq("zero get() subrequests spent", kv.gets, 0);
  check("stayed within the subrequest budget", kv.lists + kv.gets <= 40, `${kv.lists} lists`);
  check("not truncated", out.truncated === false);

  // Legacy records (written before metadata) still need a get each, so the
  // export must page rather than blow the budget — and the cursor it hands back
  // has to be one KV itself produced, not a key name.
  const kv2 = new FakeKV();
  for (let i = 0; i < 200; i++) {
    await kv2.put(`signup:v${String(i).padStart(3, "0")}@b.co`,
      JSON.stringify({ email: `v${i}@b.co`, ts: "2026-08-04T00:00:00Z" }));  // no metadata
  }
  kv2.gets = 0; kv2.lists = 0;
  const p1 = await exportRecords({ WAITLIST: kv2 }, "signup:", {});
  check("legacy export truncates instead of exceeding budget", p1.truncated === true);
  check("stayed within budget", kv2.lists + kv2.gets <= 40, `${kv2.lists} lists + ${kv2.gets} gets`);
  check("returned a resumable cursor", typeof p1.cursor === "string" && p1.cursor.length > 0);
  const p2 = await exportRecords({ WAITLIST: kv2 }, "signup:", { cursor: p1.cursor });
  check("cursor resumes and yields new records", p2.records.length > 0);
  const overlap = p1.records.filter((a) => p2.records.some((b) => b.email === a.email));
  await eq("pages do not overlap", overlap.length, 0);
}

// ── export auth ────────────────────────────────────────────────────────────
console.log("export auth");
{
  const kv = new FakeKV();
  let r = await waitlistGet({ request: new Request("https://x/api/waitlist"), env: { WAITLIST: kv } });
  await eq("no token secret set -> 405", r.status, 405);
  r = await waitlistGet({ request: new Request("https://x/api/waitlist?token=wrong"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("wrong token -> 403", r.status, 403);
  r = await waitlistGet({ request: new Request("https://x/api/waitlist?token=right"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("correct token -> 200", r.status, 200);
  r = await contactGet({ request: new Request("https://x/api/contact?token=wrong"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("contact export honours the same token", r.status, 403);

  r = await quoteGet({ request: new Request("https://x/api/quote"), env: { WAITLIST: kv } });
  await eq("quote export with no token secret set -> 405", r.status, 405);
  r = await quoteGet({ request: new Request("https://x/api/quote?token=right"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("quote export accepts correct token", r.status, 200);
  r = await quoteGet({ request: new Request("https://x/api/quote?token=wrong"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("quote export rejects incorrect token", r.status, 403);
  r = await quoteGet({ request: new Request("https://x/api/quote"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("quote export rejects missing token", r.status, 403);
  r = await quoteGet({ request: new Request("https://x/api/quote?token=r%C3%AFght"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  await eq("quote export rejects non-ASCII token", r.status, 403);
}

// ── quote POST ─────────────────────────────────────────────────────────────
// This endpoint accepts 20 MB of photos and writes to R2, KV and Resend, and it
// had NEITHER of the two guards its siblings have — its only protection was a
// rate limiter that fails open by design. The honeypot field has shipped on
// site/replacement-parts.html all along; the server never read it.
console.log("quote POST");
{
  const env = { WAITLIST: new FakeKV() };

  function multipart(fields) {
    const fd = new FormData();
    for (const [k, v] of Object.entries(fields)) fd.append(k, v);
    return fd;
  }
  function quoteReq(fields, headers) {
    return new Request("https://datumlaboratories.com/api/quote", {
      method: "POST", body: multipart(fields),
      headers: Object.assign({ origin: "https://datumlaboratories.com" }, headers || {}),
    });
  }

  let r = await quotePost({
    request: quoteReq({ name: "A", shop: "S", email: "a@b.co" },
                      { origin: "https://evil.example" }), env });
  await eq("foreign origin -> 403", r.status, 403);
  await eq("foreign origin wrote nothing", env.WAITLIST.puts, 0);

  r = await quotePost({
    request: quoteReq({ name: "A", shop: "S", email: "a@b.co", hp_field: "AcmeCorp" }), env });
  await eq("honeypot -> 200", r.status, 200);
  await eq("honeypot stored nothing", env.WAITLIST.puts, 0);

  // ...and the honeypot must be checked BEFORE validation, or a bot learns
  // which of its fields were wrong.
  r = await quotePost({
    request: quoteReq({ name: "", shop: "", email: "nope", hp_field: "AcmeCorp" }), env });
  await eq("honeypot short-circuits validation", r.status, 200);

  r = await quotePost({
    request: quoteReq({ name: "A", shop: "S", email: "not-an-email" }), env });
  await eq("same-origin submission reaches validation", r.status, 422);
}

// ── a quote export must not be lossy ───────────────────────────────────────
// exportRecords returns KV metadata VERBATIM whenever it carries an `email`,
// so writing a hand-built summary there makes the export free and silently
// incomplete: the customer's description, the referrer, the CamScan bundle and
// the per-photo details all stop being exported, and `photos` turns from an
// array of objects into an integer.
console.log("quote export completeness");
{
  const env = { WAITLIST: new FakeKV(), WAITLIST_TOKEN: "right" };
  const fd = new FormData();
  fd.append("name", "A"); fd.append("shop", "S"); fd.append("email", "a@b.co");
  fd.append("description", "x".repeat(1200));
  const png = new Uint8Array(64);
  png.set([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A], 0);
  fd.append("photos", new File([png], "p.png", { type: "image/png" }));
  const r = await quotePost({
    request: new Request("https://datumlaboratories.com/api/quote", {
      method: "POST", body: fd,
      headers: { origin: "https://datumlaboratories.com" } }), env });
  await eq("submission stored", (await parse(r)).stored, true);

  const g = await quoteGet({
    request: new Request("https://x/api/quote?token=right"), env });
  const body = await parse(g);
  await eq("one quote exported", body.count, 1);
  const q = body.quotes[0];
  check("the description survives the round trip",
    q.description && q.description.length === 1200,
    `got ${JSON.stringify(q.description || "").slice(0, 40)}`);
  check("photos is still an array of objects, not a count",
    Array.isArray(q.photos) && q.photos.length === 1 && !!q.photos[0].filename,
    JSON.stringify(q.photos));
}

// ── quote export stays inside the subrequest budget ────────────────────────
// A Worker invocation is capped at 50 subrequests on the free plan. The old
// hand-rolled loop issued one KV.get() per key, so the export worked in testing
// and started throwing at roughly 49 stored quotes.
console.log("quote export");
{
  const kv = new FakeKV();
  for (let i = 0; i < 120; i++) {
    const ts = `2026-08-${String((i % 28) + 1).padStart(2, "0")}T00:00:00.000Z`;
    await kv.put(`quote:${ts}:${i}`, JSON.stringify({ ts, email: `a${i}@b.co` }),
                 { metadata: { kind: "replacement_part", email: `a${i}@b.co`, ts } });
  }
  kv.gets = 0; kv.lists = 0;
  const r = await quoteGet({
    request: new Request("https://x/api/quote?token=right"),
    env: { WAITLIST: kv, WAITLIST_TOKEN: "right" } });
  const body = await parse(r);
  await eq("120 stored quotes still export", r.status, 200);
  await eq("metadata rows cost no gets", kv.gets, 0);
  check("subrequests stay under the 50-per-invocation cap",
    kv.gets + kv.lists < 50, `used ${kv.gets + kv.lists}`);
  await eq("every record returned", body.count, 120);
}

// ── fitsMetadata ───────────────────────────────────────────────────────────
console.log("fitsMetadata");
check("small record fits", fitsMetadata({ email: "a@b.co", ts: "x" }) !== null);
check("oversized record rejected (KV caps metadata at 1 KiB)",
  fitsMetadata({ email: "a@b.co", message: "x".repeat(5000) }) === null);


// ── Stripe checkout ────────────────────────────────────────────────────────
// fetch is the only way out of these Functions, so a recording fake stands in
// for Stripe and Resend: every call is kept, and each test says what it returns.
const realFetch = globalThis.fetch;
function fakeFetch(handler) {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init: init || {} });
    return handler(String(url), init || {});
  };
  return calls;
}
const stripeOk = () => new Response(JSON.stringify({ id: "cs_test_1", url: "https://checkout.stripe.com/c/pay/cs_test_1" }),
                                   { status: 200, headers: { "content-type": "application/json" } });
const buy = (body, origin) => req("https://datumlaboratories.com/api/checkout", { body, origin });

console.log("checkout");
{
  const env = { STRIPE_SECRET_KEY: "sk_test_x", WAITLIST: new FakeKV() };
  const calls = fakeFetch(stripeOk);

  let r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }, "https://evil.example"), env });
  await eq("foreign origin refused", r.status, 403);
  r = await checkoutPost({ request: buy({ sku: "nope" }), env });
  await eq("unknown product 404", r.status, 404);
  r = await checkoutPost({ request: buy({ sku: "setpoint-fixed", quantity: 1 }), env });
  await eq("assembled unit refused until the FCC SDoC is done", r.status, 409);
  await eq("…and says why", (await parse(r)).error, "not_for_sale");
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 0 }), env });
  await eq("quantity 0 refused", r.status, 422);
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 11 }), env });
  await eq("quantity over the cap refused", r.status, 422);
  await eq("nothing reached Stripe for any refusal", calls.length, 0);

  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env: { WAITLIST: new FakeKV() } });
  await eq("no secret key: 503, not a crash", r.status, 503);

  // The real thing — and a buyer who edited the page to pay 1 cent.
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 3, unit_amount: 1, price: 1 }), env });
  const out = await parse(r);
  await eq("returns the Stripe URL", out.url, "https://checkout.stripe.com/c/pay/cs_test_1");
  await eq("one call to Stripe", calls.length, 1);
  const sent = new URLSearchParams(calls[0].init.body);
  await eq("posted to the Checkout Sessions API", calls[0].url, "https://api.stripe.com/v1/checkout/sessions");
  await eq("authorised with the secret key", calls[0].init.headers.authorization, "Bearer sk_test_x");
  // 3 kits with all 25 founding units unsold: the founding price, from the
  // catalog — the 1-cent price the "buyer" sent is ignored either way.
  await eq("price comes from the catalog, never the browser",
    sent.get("line_items[0][price_data][unit_amount]"), String(CATALOG["diy-kit"].founding.unit_amount));
  await eq("quantity carried", sent.get("line_items[0][quantity]"), "3");
  await eq("shipping = first + 2 extra",
    sent.get("shipping_options[0][shipping_rate_data][fixed_amount][amount]"), String(600 + 2 * 200));
  await eq("US shipping address required", sent.get("shipping_address_collection[allowed_countries][0]"), "US");
  await eq("sku rides in metadata for the webhook", sent.get("metadata[sku]"), "diy-kit");
  check("returns to /order-complete with the session id",
    sent.get("success_url") === "https://datumlaboratories.com/order-complete?session={CHECKOUT_SESSION_ID}");
  check("no tax params unless STRIPE_AUTOMATIC_TAX=1", sent.get("automatic_tax[enabled]") === null);

  const envTax = { ...env, STRIPE_AUTOMATIC_TAX: "1" };
  await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env: envTax });
  await eq("automatic tax switched on by the env var",
    new URLSearchParams(calls[1].init.body).get("automatic_tax[enabled]"), "true");

  // Stock: a counted batch stops selling at zero.
  const kv = new FakeKV();
  await kv.put("stock:diy-kit", "2");
  const envStock = { STRIPE_SECRET_KEY: "sk_test_x", WAITLIST: kv };
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 3 }), env: envStock });
  await eq("more than the stock left: refused", (await parse(r)).error, "not_enough_stock");
  await kv.put("stock:diy-kit", "0");
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env: envStock });
  await eq("sold out at zero", (await parse(r)).error, "sold_out");

  // Stripe refusing (bad params) must not leak its message to the buyer.
  fakeFetch(() => new Response(JSON.stringify({ error: { message: "Invalid param: line_items" } }), { status: 400 }));
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env });
  const bad = await parse(r);
  await eq("Stripe error → 502", r.status, 502);
  check("Stripe's message not shown to the buyer", !JSON.stringify(bad).includes("line_items"));

  globalThis.fetch = realFetch;
  check("stripeForm encodes nested arrays",
    stripeForm({ a: [{ b: { c: 1 } }], d: "x" }).toString() === "a%5B0%5D%5Bb%5D%5Bc%5D=1&d=x");
  check("shippingFor one kit is the base rate", shippingFor(CATALOG["diy-kit"], 1) === 600);
}


// ── Founding price, 3-pack and the public product lookup ───────────────────
console.log("pricing rules");
{
  const kit = CATALOG["diy-kit"];
  await eq("founding price while the whole order fits", priceFor(kit, 2, 25).unit_amount, 2900);
  await eq("…not when the order is bigger than what is left", priceFor(kit, 3, 2).tier, "volume");
  await eq("…and never when sales are not being counted", priceFor(kit, 1, null).tier, "regular");
  await eq("3-pack price at 3 or more", priceFor(kit, 3, 0).unit_amount, 3300);
  await eq("$99 for three", priceFor(kit, 3, 0).unit_amount * 3, 9900);
  await eq("regular price for 1–2 after the founding batch", priceFor(kit, 2, 0).unit_amount, 3900);

  const kv = new FakeKV();
  const env = { STRIPE_SECRET_KEY: "sk_test_x", WAITLIST: kv };
  const calls = fakeFetch(stripeOk);
  await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 2 }), env });
  let sent = new URLSearchParams(calls.at(-1).init.body);
  await eq("checkout charges the founding price", sent.get("line_items[0][price_data][unit_amount]"), "2900");
  await eq("…and tells the webhook so", sent.get("metadata[tier]"), "founding");
  check("…and names it on Stripe's page", sent.get("line_items[0][price_data][product_data][name]").includes("founding"));

  await kv.put("sold:diy-kit:founding", "25");
  await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 3 }), env });
  sent = new URLSearchParams(calls.at(-1).init.body);
  await eq("after 25 founding sales, 3 kits get the 3-pack price", sent.get("line_items[0][price_data][unit_amount]"), "3300");
  await eq("…tier volume", sent.get("metadata[tier]"), "volume");
  globalThis.fetch = realFetch;

  // The public lookup the pages read.
  const info = async (sku, e) => parse(await checkoutGet({ request: new Request("https://x/api/checkout?sku=" + sku), env: e }));
  const kv2 = new FakeKV(); await kv2.put("sold:diy-kit:founding", "7");
  let i = await info("diy-kit", { WAITLIST: kv2 });
  await eq("lookup: founding units left", i.founding.left, 18);
  await eq("lookup: for sale", i.for_sale, true);
  i = await info("setpoint-fixed", { WAITLIST: kv2 });
  await eq("lookup: assembled not for sale", i.for_sale, false);
  check("lookup: says why", i.unavailable_reason.includes("FCC"));
  i = await info("diy-kit", {});
  await eq("lookup without KV offers no founding price", i.founding, null);
  const r = await checkoutGet({ request: new Request("https://x/api/checkout?sku=nope"), env: {} });
  await eq("lookup: unknown sku 404", r.status, 404);
  const leak = JSON.stringify(await info("diy-kit", { WAITLIST: kv2, WAITLIST_TOKEN: "t" }));
  check("lookup never returns orders", !leak.includes("orders"));
}

// ── Stripe webhook ─────────────────────────────────────────────────────────
console.log("stripe webhook");
async function sign(payload, secret, t) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`${t}.${payload}`)));
  return `t=${t},v1=${[...sig].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
}
const hook = async (event, env, { secret = "whsec_test", t = Math.floor(Date.now() / 1000), header } = {}) => {
  const payload = JSON.stringify(event);
  const h = header !== undefined ? header : await sign(payload, secret, t);
  return webhookPost({ request: new Request("https://datumlaboratories.com/api/stripe-webhook",
    { method: "POST", headers: { "stripe-signature": h }, body: payload }), env });
};
const paidSession = {
  id: "evt_1", type: "checkout.session.completed",
  data: { object: {
    id: "cs_test_1", created: 1797000000, payment_status: "paid", amount_total: 8300, currency: "usd",
    metadata: { sku: "diy-kit", quantity: "2" },
    customer_details: { email: "buyer@example.com", name: "Pat Buyer", phone: "+15555550100" },
    collected_information: { shipping_details: { name: "Pat Buyer", address: {
      line1: "1 Main St", city: "Kennesaw", state: "GA", postal_code: "30144", country: "US" } } },
  } },
};
{
  const kv = new FakeKV();
  await kv.put("stock:diy-kit", "25");
  const env = { STRIPE_WEBHOOK_SECRET: "whsec_test", WAITLIST: kv, RESEND_API_KEY: "re_x",
                ORDER_NOTIFY_TO: "orders@datumlaboratories.com" };
  const calls = fakeFetch(() => new Response("{}", { status: 200 }));

  let r = await hook(paidSession, env, { header: "" });
  await eq("unsigned request refused", r.status, 400);
  r = await hook(paidSession, env, { secret: "whsec_wrong" });
  await eq("wrong secret refused", r.status, 400);
  r = await hook(paidSession, env, { t: Math.floor(Date.now() / 1000) - 3600 });
  await eq("stale (replayed) signature refused", r.status, 400);
  await eq("nothing stored or sent for any refusal", calls.length + (await kv.get("order:cs_test_1") ? 1 : 0), 0);

  r = await hook(paidSession, env);
  await eq("signed, paid order accepted", (await parse(r)).result, "recorded");
  const order = JSON.parse(await kv.get("order:cs_test_1"));
  await eq("order stored with the buyer's email", order.email, "buyer@example.com");
  await eq("…and the ship-to address", order.address.postal_code, "30144");
  await eq("stock counted down by the quantity", await kv.get("stock:diy-kit"), "23");
  await eq("one email sent", calls.length, 1);
  const mail = JSON.parse(calls[0].init.body);
  await eq("…to the order inbox", mail.to[0], "orders@datumlaboratories.com");
  check("…naming the product and the address", mail.html.includes("Kennesaw") && mail.subject.includes("Setpoint DIY Kit"));
  await eq("…replying to the buyer", mail.reply_to, "buyer@example.com");

  r = await hook(paidSession, env);
  await eq("Stripe's retry is recognised", (await parse(r)).result, "duplicate");
  await eq("no second email, no second count", calls.length + Number(await kv.get("stock:diy-kit")), 1 + 23);
  const founding = JSON.parse(JSON.stringify(paidSession));
  founding.id = "evt_f"; founding.data.object.id = "cs_test_f"; founding.data.object.metadata.tier = "founding";
  await hook(founding, env);
  await eq("a founding sale is counted toward the 25", await kv.get("sold:diy-kit:founding"), "2");
  await hook(founding, env);
  await eq("…once, even when Stripe retries", await kv.get("sold:diy-kit:founding"), "2");

  const unpaid = JSON.parse(JSON.stringify(paidSession));
  unpaid.data.object.id = "cs_test_2"; unpaid.data.object.payment_status = "unpaid";
  r = await hook(unpaid, env);
  await eq("a session not yet paid is not an order", (await parse(r)).result, "not_paid_yet");

  const inv = { id: "evt_2", type: "invoice.paid", data: { object: {
    id: "in_1", number: "DL-0001", amount_paid: 12500, currency: "usd",
    customer_name: "Joseph W", customer_email: "joe@example.com",
    hosted_invoice_url: "https://invoice.stripe.com/i/x" } } };
  r = await hook(inv, env);
  await eq("paid invoice → notified", (await parse(r)).result, "notified");
  check("invoice email names the amount and the customer",
    JSON.parse(calls.at(-1).init.body).subject === "Invoice paid — $125.00 from Joseph W");

  r = await hook({ id: "evt_3", type: "customer.created", data: { object: {} } }, env);
  await eq("other events acknowledged and ignored", (await parse(r)).result, "ignored");

  check("signature check rejects a tampered body",
    !(await verifyStripeSignature('{"x":2}', await sign('{"x":1}', "s", 100), "s", 100)));
  globalThis.fetch = realFetch;
}

// ── holds, resumable webhook, test mode, Payment Links, refunds ──────────
console.log("holds and webhook recovery");
{
  const kv = new FakeKV();
  await kv.put("stock:diy-kit", "3");
  const env = { STRIPE_SECRET_KEY: "sk_test_x", STRIPE_WEBHOOK_SECRET: "whsec_test", WAITLIST: kv,
                RESEND_API_KEY: "re_x", ORDER_NOTIFY_TO: "o@x.co" };
  let n = 0;
  const calls = fakeFetch((url) => url.includes("stripe.com")
    ? new Response(JSON.stringify({ id: "cs_h" + (++n), url: "https://checkout.stripe.com/x" }), { status: 200 })
    : new Response("{}", { status: 200 }));

  // Open checkouts hold stock and the founding price, so 40 tabs can't all get $29.
  let r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 2 }), env });
  await eq("first checkout opens", r.status, 200);
  const sent = new URLSearchParams(calls.at(-1).init.body);
  check("session expires in about 31 minutes",
    Math.abs(Number(sent.get("expires_at")) - (Date.now() / 1000 + 31 * 60)) < 5);
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 2 }), env });
  await eq("held units can't be sold twice", (await parse(r)).error, "not_enough_stock");
  let info = await (await checkoutGet({ request: new Request("https://x/api/checkout?sku=diy-kit"), env })).json();
  await eq("founding count shown net of open checkouts", info.founding.left, 23);

  // Paying releases the hold and counts the sale once.
  const paid = JSON.parse(JSON.stringify(paidSession));
  paid.data.object.id = "cs_h1"; paid.data.object.metadata.tier = "founding";
  paid.data.object.payment_intent = "pi_h1"; paid.livemode = true;
  r = await hook(paid, env);
  await eq("paid session recorded", (await parse(r)).result, "recorded");
  info = await (await checkoutGet({ request: new Request("https://x/api/checkout?sku=diy-kit"), env })).json();
  await eq("…hold released, sale counted (25 - 2 sold)", info.founding.left, 23);
  await eq("…stock down by 2", await kv.get("stock:diy-kit"), "1");

  // Expired session gives its hold back.
  await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env });
  r = await hook({ id: "evt_x", type: "checkout.session.expired", data: { object: { id: "cs_h2", metadata: { sku: "diy-kit" } } } }, env);
  await eq("expired session released", (await parse(r)).result, "released");
  r = await checkoutPost({ request: buy({ sku: "diy-kit", quantity: 1 }), env });
  await eq("…so the last unit can be bought again", r.status, 200);

  // A failed email must make Stripe retry, and the retry must finish the job.
  const kv2 = new FakeKV(); await kv2.put("stock:diy-kit", "10");
  const env2 = { ...env, WAITLIST: kv2 };
  let failMail = true;
  fakeFetch(() => new Response("{}", { status: failMail ? 500 : 200 }));
  const p2 = JSON.parse(JSON.stringify(paidSession)); p2.data.object.id = "cs_r1";
  r = await hook(p2, env2);
  await eq("email failure -> 500 so Stripe retries", r.status, 500);
  await eq("…stock already counted once", await kv2.get("stock:diy-kit"), "8");
  failMail = false;
  r = await hook(p2, env2);
  await eq("retry finishes (not 'duplicate')", (await parse(r)).result, "recorded");
  await eq("…without counting stock twice", await kv2.get("stock:diy-kit"), "8");

  // Test-mode purchases don't touch the real counts or the order export.
  const mailLog = fakeFetch(() => new Response("{}", { status: 200 }));
  const t = JSON.parse(JSON.stringify(paidSession));
  t.livemode = false; t.data.object.id = "cs_t1"; t.data.object.metadata.tier = "founding";
  await hook(t, env2);
  await eq("test order leaves stock alone", await kv2.get("stock:diy-kit"), "8");
  check("…and the founding count", !(await kv2.get("sold:diy-kit:founding")));
  check("…stored apart from real orders", (await kv2.get("testorder:cs_t1")) && !(await kv2.get("order:cs_t1")));
  check("…and the email says TEST", JSON.parse(mailLog.at(-1).init.body).subject.startsWith("[TEST]"));

  // A Payment Link (no catalog SKU) is a payment, not a kit order.
  const pl = JSON.parse(JSON.stringify(paidSession));
  pl.data.object.id = "cs_pl"; pl.data.object.metadata = {}; pl.data.object.amount_total = 12100;
  await hook(pl, env2);
  await eq("payment link leaves stock alone", await kv2.get("stock:diy-kit"), "8");
  check("…and is emailed as a payment",
    JSON.parse(mailLog.at(-1).init.body).subject === "Payment received — Payment Link or other checkout ($121.00)");

  // Full refund puts the units back; repeated delivery doesn't double it.
  const fr = JSON.parse(JSON.stringify(paidSession));
  fr.data.object.id = "cs_f1"; fr.data.object.metadata.tier = "founding"; fr.data.object.payment_intent = "pi_f1";
  await hook(fr, env2);
  await eq("founding sale counted", await kv2.get("sold:diy-kit:founding"), "2");
  const refund = { id: "evt_rf", type: "charge.refunded", data: { object: {
    payment_intent: "pi_f1", amount: 8300, amount_refunded: 8300, refunded: true, currency: "usd" } } };
  r = await hook(refund, env2);
  await eq("full refund handled", (await parse(r)).result, "refunded");
  await eq("…founding units returned", await kv2.get("sold:diy-kit:founding"), "0");
  await eq("…stock returned", await kv2.get("stock:diy-kit"), "8");
  await eq("…order marked refunded", JSON.parse(await kv2.get("order:cs_f1")).status, "refunded");
  r = await hook(refund, env2);
  await eq("…a repeat delivery changes nothing", await kv2.get("stock:diy-kit"), "8");
  globalThis.fetch = realFetch;
}

// ── trial requests: stored AND emailed, so a lead can't sit unseen in KV ───
console.log("trial");
{
  const url = "https://datumlaboratories.com/api/trial";
  const calls = fakeFetch(() => new Response("{}", { status: 200 }));
  const env = { WAITLIST: new FakeKV(), RESEND_API_KEY: "re_x", QUOTE_NOTIFY_TO: "owner@x.co", WAITLIST_TOKEN: "t" };
  const good = { business: "Joe's <Diner>", name: "Joe", email: "joe@diner.co", use: "walk-in", units: "3",
                 location: "Macon, GA", source: "referral", message: "Compressor died in July" };

  let r = await trialPost({ request: req(url, { body: good }), env });
  let j = await parse(r);
  check("trial request stored and emailed", r.status === 200 && j.stored && j.emailed, JSON.stringify(j));
  const mail = JSON.parse(calls.at(-1).init.body);
  await eq("email goes to the owner", mail.to[0], "owner@x.co");
  await eq("reply goes straight to the business", mail.reply_to, "joe@diner.co");
  await eq("subject names business and units", mail.subject, "Trial request — Joe's <Diner> (3 units)");
  check("email says how they heard", mail.html.includes("Heard via") && mail.html.includes("referral"));
  check("email body is escaped", mail.html.includes("Joe&#39;s &lt;Diner&gt;") && !mail.html.includes("<Diner>"));

  r = await trialPost({ request: req(url, { body: good }), env });
  await eq("repeat within a minute -> 429", r.status, 429);

  const puts = env.WAITLIST.puts, sent = calls.length;
  r = await trialPost({ request: req(url, { body: { ...good, email: "bot@x.co", hp_field: "http://spam" } }), env });
  check("honeypot: ok, nothing stored or sent", r.status === 200 && env.WAITLIST.puts === puts && calls.length === sent);

  r = await trialPost({ request: req(url, { body: { ...good, email: "a@b.co", business: "" } }), env });
  await eq("business required", r.status, 422);
  r = await trialPost({ request: req(url, { body: { ...good, email: "nope" } }), env });
  await eq("bad email -> 422", r.status, 422);
  r = await trialPost({ request: req(url, { body: good, origin: "https://evil.example" }), env });
  await eq("foreign origin -> 403", r.status, 403);

  r = await trialPost({ request: req(url, { body: { ...good, email: "u@v.co", use: "<script>" } }), env });
  const stored = [...env.WAITLIST.store.entries()].filter(([k]) => k.startsWith("trial:")).map(([, v]) => JSON.parse(v.value));
  check("unknown use falls back to other", stored.some((x) => x.email === "u@v.co" && x.use === "other"));
  r = await trialPost({ request: req(url, { body: { ...good, email: "s@v.co", source: "<b>" } }), env });
  const all = [...env.WAITLIST.store.entries()].filter(([k]) => k.startsWith("trial:")).map(([, v]) => JSON.parse(v.value));
  check("unknown source is dropped", all.some((x) => x.email === "s@v.co" && x.source === ""));

  r = await trialGet({ request: new Request(url + "?token=t"), env });
  j = await parse(r);
  await eq("export lists stored requests", j.count, 3);
  r = await trialGet({ request: new Request(url + "?token=wrong"), env });
  await eq("export needs the token", r.status, 403);

  // Email works even without KV; with neither, the visitor is told to email.
  r = await trialPost({ request: req(url, { body: good }), env: { RESEND_API_KEY: "re_x", TRIAL_NOTIFY_TO: "t@x.co" } });
  j = await parse(r);
  check("no KV but emailed -> ok", r.status === 200 && j.emailed && !j.stored);
  await eq("TRIAL_NOTIFY_TO is used when set", JSON.parse(calls.at(-1).init.body).to[0], "t@x.co");
  r = await trialPost({ request: req(url, { body: good }), env: {} });
  await eq("nowhere to deliver -> 503", r.status, 503);
  globalThis.fetch = realFetch;
}

console.log(failures === 0 ? "\nALL PASS" : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
