# Selling assembled Setpoint units: the launch pack

Everything needed to sell the assembled **Setpoint USB ($59)** and **Setpoint
Battery ($69)** is built and waiting behind one gate: **the FCC Part 15B SDoC
test.** Until a signed test report is on file, assembled units are **not** for
sale. That covers checkout, the website, invoices and in-person sales. Loaner
pilots stay fine (`PILOT_OFFER.md`).

## What is already done

| Piece | Where | State |
|---|---|---|
| Products, prices, shipping | `functions/api/_catalog.js` (`setpoint-fixed`, `setpoint-portable`) | `available: false` |
| Checkout for them | `/buy?sku=setpoint-fixed`, `/buy?sku=setpoint-portable` | Shows "not yet for sale" with the reason; checkout refuses (409) |
| Homepage cards | `site/index.html` pricing cards | Switch themselves to **Buy — $59 / $69** the moment the catalog says `available: true` |
| Order emails, stock count | `functions/api/stripe-webhook.js` | Work for any product |
| Restaurant installs | Stripe invoice (`QUOTE_TEMPLATE.md`) | Add an install line; see below |
| Launch email to the waitlist | `LAUNCH_EMAILS.md` email B | Ready to send |
| Label artwork with FCC text | `LABEL_TEMPLATE.md` | Ready to print |

A CI test blocks the switch until the SDoC record below exists. Flipping the flag
without it fails the test suite on purpose.

## Launch day, in order

1. **Pass the FCC test** (`COMPLIANCE.md` covers what the lab tests and how to pick one):
   2–3 units of the final build, in the final enclosure, on firmware 2.9.6.
2. **Record the SDoC.** Copy the template below to `docs/compliance/SDOC.md`,
   fill every field from the signed lab report, and file the report PDF itself
   with your business records (not in this public repo).
3. **Product liability insurance bound** (CGL $1M/$2M with products coverage).
   Buyers, restaurants especially, will ask for the certificate.
4. **Label every unit** with the `LABEL_TEMPLATE.md` artwork: it has the
   "Contains FCC ID: 2AC7Z-ESPC3WROOM02" line and the §15.19 statement.
5. **Add the manual statements below** to `USER_MANUAL.md` and the printed
   quick-start card.
6. **Photograph an assembled unit in its enclosure** and put it on `/buy`. The
   page currently shows the kit photo for assembled units too.
7. **Set stock:** KV `WAITLIST` → `stock:setpoint-fixed`, `stock:setpoint-portable`
   = units built and QC-passed (`QC_CHECKLIST.md`).
8. **Flip the switch:** in `_catalog.js`, set `available: true` on each, and
   update `tests/test_site_checkout.py::test_assembled_units_cannot_be_checked_out_yet`
   (it will tell you what it needs). Deploy.
9. **Check it live:** the homepage cards show Buy buttons, `/buy?sku=setpoint-fixed`
   checks out, and an order email arrives. Then send **email B** from
   `LAUNCH_EMAILS.md`.
10. **Tidy the static text** later: the cards' "not yet for sale" badges and
    "Why you can't buy it yet" boxes are hidden by script once the catalog
    flips, but they stay in the HTML. Rewrite them and update the matching tests
    in `tests/test_site_guards.py` in the same commit.

**Shipping the Battery model:** it ships with a lithium-ion cell installed in
equipment. Check USPS Publication 52's current rules for batteries installed in
equipment, and mark the package as they require, before the first shipment.

## SDoC record (copy to `docs/compliance/SDOC.md`)

47 CFR §2.1077 requires this compliance information to accompany the product
(in the manual or on a card) and to be kept on file. Fill every bracket.

```
Supplier's Declaration of Conformity — 47 CFR §2.1077

Product:            Setpoint wireless temperature monitor
Models:             SETPOINT-F-C3 (USB powered), SETPOINT-P-C3 (battery)
Contains FCC ID:    2AC7Z-ESPC3WROOM02
Rules:              FCC Part 15, Subpart B, Class B digital device

Statement:          This device complies with part 15 of the FCC Rules.
                    Operation is subject to the following two conditions:
                    (1) This device may not cause harmful interference, and
                    (2) this device must accept any interference received,
                    including interference that may cause undesired operation.

Test lab:           [lab name, city]
Test report no.:    [number]          Date: [YYYY-MM-DD]
Hardware revision:  Rev 2 [board revision], enclosure [version]
Firmware:           2.9.6

Responsible party (US):
                    Datum Laboratories LLC
                    [street address, city, state ZIP]
                    [phone] · support@datumlaboratories.com

Signed:             [name], [title]     Date: [YYYY-MM-DD]
```

## Statements for the user manual and quick-start card

Put these in a "Regulatory information" section, alongside the SDoC compliance
information above.

**§15.19 (also on the device label):**

> This device complies with part 15 of the FCC Rules. Operation is subject to
> the following two conditions: (1) This device may not cause harmful
> interference, and (2) this device must accept any interference received,
> including interference that may cause undesired operation.

**§15.21:**

> Changes or modifications not expressly approved by Datum Laboratories LLC
> could void the user's authority to operate the equipment.

**§15.105(b), Class B:**

> Note: This equipment has been tested and found to comply with the limits for a
> Class B digital device, pursuant to part 15 of the FCC Rules. These limits are
> designed to provide reasonable protection against harmful interference in a
> residential installation. This equipment generates, uses and can radiate radio
> frequency energy and, if not installed and used in accordance with the
> instructions, may cause harmful interference to radio communications. However,
> there is no guarantee that interference will not occur in a particular
> installation. If this equipment does cause harmful interference to radio or
> television reception, which can be determined by turning the equipment off and
> on, the user is encouraged to try to correct the interference by one or more of
> the following measures:
> - Reorient or relocate the receiving antenna.
> - Increase the separation between the equipment and receiver.
> - Connect the equipment into an outlet on a circuit different from that to
>   which the receiver is connected.
> - Consult the dealer or an experienced radio/TV technician for help.

**Module integration:** also check Espressif's integration notes for the
ESP32-C3-WROOM-02 for any end-product text they require (for example an RF
exposure separation statement), and ask the lab to confirm the final wording.

## Restaurant installs (sold by invoice)

The unit itself sells through checkout or on the same invoice. Add the install
as its own line on a Stripe invoice (`QUOTE_TEMPLATE.md`):

| Line | Suggested price |
|---|---|
| Setpoint USB × [n] | $59 each |
| On-site install and setup (hub, probes, alerts to phones), first site | $150–300 |
| Optional mini-PC as the hub, configured | quoted at cost + setup |

Pilot customers already have loaner units in place: on day 25–30, send this
invoice for the units they keep, and collect the loaners they don't.

---

*Not legal advice. Confirm the labeling and manual wording with your test lab;
the lab's report is the authority on what your product was tested to.*
