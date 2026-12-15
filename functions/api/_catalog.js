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

// Shipping for `qty` of one product, in cents.
export function shippingFor(item, qty) {
  const s = item.shipping;
  return s.first + s.each_additional * Math.max(0, qty - 1);
}
