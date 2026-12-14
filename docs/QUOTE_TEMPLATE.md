# Quoting and getting paid for custom work

How a replacement-part or CAD job goes from "send me a photo" to money in the
bank. Retail kits are different: they sell themselves through `/buy` and Stripe
Checkout (see `site/README.md`). Quoted work is invoiced by hand from the Stripe
Dashboard, and the site's webhook emails you when each invoice is paid.

> Not legal or tax advice. Have an accountant confirm how Georgia taxes
> design-only work versus a physical part before the first invoice.

## The flow

| Step | You do | Customer pays |
|---|---|---|
| 1. Quote | Send the email below within one business day | — |
| 2. Approve | They reply "approved" — keep that email | Under $75: **all of it**. Otherwise: **50% deposit** |
| 3. Test fit | Print and mail the test strip (from the deposit) | — |
| 4. Fit confirmed | Print the final part | **Balance**, before it ships |
| 5. Ship | Pirate Ship label, tracking in the email | — |

**Ship only after the balance is paid.** The webhook's "Invoice paid" email is the go signal.

## Sending an invoice in Stripe

1. **Dashboard → Invoices → Create invoice.** Pick or add the customer (name, email).
2. Add **one line per item from the quote** (design, test fit, final print, shipping),
   or for a deposit, a single line: *"50% deposit — Super Duty running board end cap
   (quote of Dec 14)"*.
3. **Payment collection:** *Request payment* → due in 7 days. Leave card and bank
   transfer (ACH) on; ACH is cheaper for larger jobs.
4. **Memo:** paste the terms below, or a link to them.
5. **Send.** Stripe emails a payment link and reminds them automatically.
6. Balance later: duplicate the invoice, change the line to *"Balance"*, send.

## Quote email (copy, fill the brackets)

> Subject: Quote — [part] for [vehicle / equipment]
>
> Hi [name],
>
> Thanks for the photos and measurements. Here's the quote:
>
> | Item | Price |
> |---|---|
> | Design: model from your photos and measurements, 2 revisions included | $[ ] |
> | Test fit: thin print of the mounting area, mailed to you | $[ ] |
> | Final part in [ASA, UV-resistant], [n] pieces | $[ ] |
> | Shipping (tracked) | $[ ] |
> | **Total** | **$[ ]** |
>
> **Timeline:** test fit in the mail within [7] days of the deposit; finished part
> ships [5] business days after you confirm the fit.
>
> **Payment:** reply "approved" and I'll send a secure invoice for the 50% deposit
> (card or bank transfer). The balance is due once you've confirmed the fit, before
> the part ships.
>
> **Terms:** see below. Any questions, just reply.
>
> TJ Allen · Datum Laboratories LLC · support@datumlaboratories.com

## Terms (paste into the invoice memo)

1. **Deposit:** 50% when you approve; non-refundable once design work starts.
   Jobs under $75 are paid in full on approval.
2. **Revisions:** two rounds of model changes are included. More are quoted first.
3. **Fit:** if the part doesn't fit, I revise the model and reprint it free.
   Parts with critical mounting points get a test fit first. If you skip the test
   fit, a reprint caused by measurements you supplied is charged at material and
   print time, quoted first.
4. **Use:** parts are not rated for structural, load-bearing, pressure-holding or
   food-contact use unless the quote says so in writing.
5. **Files:** you get the part. The CAD/STEP file is available for an added fee.
6. **Shipping:** the balance is due before the finished part ships. Tracking is
   emailed when the label is printed.

Point 3 is the same promise the replacement-parts page makes (step 3 and its
"What if the part doesn't fit?" FAQ). Change them together.

**Which jobs get a test fit:** anything that mounts to holes, clips or brackets
whose positions came from the customer's measurements (the running board end cap
is the model case). Skip it for simple parts (clips, knobs, spacers): mailing a
test piece costs more than reprinting the part, so those are reprinted free.
