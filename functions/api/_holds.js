// Units held by open Stripe Checkout sessions.
//
// Stock and the founding-batch count only change when the webhook sees a
// payment, but a session keeps the price it was created with until it expires.
// Without holds, 40 people who open checkout before anyone pays all get the
// founding price and all count against stock that only exists 25 times.
//
// So checkout.js records each session's quantity here when it creates the
// session (sessions expire after SESSION_TTL_SEC), and the counts that decide
// price and availability subtract what is held. The webhook releases the hold
// when the payment is recorded or the session expires; an abandoned one simply
// ages out.
//
// One KV key per product (`holds:<sku>`) holding { sessionId: {qty, founding, exp} }.
// A read costs a KV get (100k/day free) rather than a list (1k/day), which
// matters because every product page view reads it. Writes are read-modify-write
// and KV is eventually consistent, so two checkouts in the same moment can still
// both see the last unit: a one-kit error caught when packing, down from an
// unbounded one.

export const SESSION_TTL_SEC = 31 * 60;   // Stripe's minimum is 30 minutes

const key = (sku) => "holds:" + sku;

async function read(env, sku, nowSec) {
  if (!env.WAITLIST) return {};
  let map = {};
  try { map = JSON.parse((await env.WAITLIST.get(key(sku))) || "{}") || {}; } catch (e) { map = {}; }
  const live = {};
  for (const [id, h] of Object.entries(map)) {
    if (h && typeof h === "object" && Number(h.exp) > nowSec) live[id] = h;
  }
  return live;
}

const now = () => Math.floor(Date.now() / 1000);

// { all, founding } units currently held for `sku`.
export async function heldUnits(env, sku) {
  const live = await read(env, sku, now());
  let all = 0, founding = 0;
  for (const h of Object.values(live)) {
    const q = parseInt(h.qty, 10) || 0;
    all += q;
    if (h.founding) founding += q;
  }
  return { all, founding };
}

export async function addHold(env, sku, sessionId, qty, founding, expSec) {
  if (!env.WAITLIST || !sessionId) return;
  const live = await read(env, sku, now());
  live[sessionId] = { qty, founding: Boolean(founding), exp: expSec };
  await env.WAITLIST.put(key(sku), JSON.stringify(live));
}

export async function releaseHold(env, sku, sessionId) {
  if (!env.WAITLIST || !sessionId || !sku) return;
  const live = await read(env, sku, now());
  if (!(sessionId in live)) return;
  delete live[sessionId];
  await env.WAITLIST.put(key(sku), JSON.stringify(live));
}
