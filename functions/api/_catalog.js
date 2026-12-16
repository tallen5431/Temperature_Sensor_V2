// What the site sells, at what price. The ONE place a price lives.
//
// Checkout builds the Stripe session from this table on the server, so a price
// can never come from the browser: a buyer who edits the page's HTML still pays
// what is written here. The site's pages print these prices too, and
// tests/test_site_checkout.py fails if a page and this table disagree — change a
// price here, then the pages, in the same commit.
//
// Not routed: Cloudflare Pages ignores files that start with `_`.
//
// Amounts are US cents.

export const CATALOG = {
  "diy-kit": {
    name: "Setpoint DIY Kit",
    description:
      "Wi-Fi temperature monitor kit: ESP32-C3 carrier board, waterproof DS18B20 probe, " +
      "TP4056 charger, switch, headers and USB-C data cable. You solder it and flash it " +
      "from your browser. 18650 cell not included.",
    unit_amount: 3900,
    // USPS Ground Advantage: one rate for the first kit, a little more for each
    // extra one in the same box (TINDIE_LISTING.md §6 has the reasoning).
    shipping: { label: "USPS Ground Advantage (tracked)", first: 600, each_additional: 200,
                min_days: 3, max_days: 7 },
    max_qty: 10,
    image: "/product-kit.jpg",
    available: true,
    // Launch offer: the first `units` kits sold at this price. Sales are counted
    // by the webhook under the KV key `sold:diy-kit:founding`; an order gets the
    // founding price only if ALL of it fits in what is left (priceFor below).
    founding: { unit_amount: 2900, units: 25 },
    // The "3-pack": three or more kits at the regular price cost this much each
    // ($99 for three). A rack or closet wants front, back and room readings.
    volume: { min_qty: 3, unit_amount: 3300 },
  },
  // Assembled units are listed so the code is ready, but they are NOT for sale:
  // a finished radio device needs its FCC Part 15B SDoC first (docs/COMPLIANCE.md).
  // Flip `available` only once the signed test report is on file. Their prices
  // match the "est." prices on the homepage tiers and the ROI calculator, so
  // launch day is a flag flip, not a repricing.
  "setpoint-fixed": {
    name: "Setpoint Fixed (USB)",
    description: "Assembled, pre-flashed and tested Setpoint probe for always-on USB power.",
    unit_amount: 5900,
    shipping: { label: "USPS Ground Advantage (tracked)", first: 600, each_additional: 200,
                min_days: 3, max_days: 7 },
    max_qty: 20,
    available: false,
    unavailable_reason: "Assembled units go on sale once FCC Part 15B testing is complete.",
  },
  "setpoint-portable": {
    name: "Setpoint Portable (battery)",
    description: "Assembled, pre-flashed and tested Setpoint probe with rechargeable battery.",
    unit_amount: 6900,
    shipping: { label: "USPS Ground Advantage (tracked)", first: 600, each_additional: 200,
                min_days: 3, max_days: 7 },
    max_qty: 20,
    available: false,
    unavailable_reason: "Assembled units go on sale once FCC Part 15B testing is complete.",
  },
};

// The unit price for an order of `qty`, and which rule set it:
//   "founding" — the launch offer, while the whole order fits in what is left
//   "volume"   — the 3-pack price, for 3 or more at the regular price
//   "regular"  — everything else
// `foundingLeft` is null when founding sales are not being counted (no KV), in
// which case the founding price is NOT offered: an uncounted offer could never end.
export function priceFor(item, qty, foundingLeft) {
  if (item.founding && foundingLeft !== null && foundingLeft !== undefined && qty <= foundingLeft) {
    return { unit_amount: item.founding.unit_amount, tier: "founding" };
  }
  if (item.volume && qty >= item.volume.min_qty) {
    return { unit_amount: item.volume.unit_amount, tier: "volume" };
  }
  return { unit_amount: item.unit_amount, tier: "regular" };
}

// Shipping for `qty` of one product, in cents.
export function shippingFor(item, qty) {
  const s = item.shipping;
  return s.first + s.each_additional * Math.max(0, qty - 1);
}
