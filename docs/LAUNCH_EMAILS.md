# Launch emails

Two emails to the people who joined the list on the homepage, the warmest
audience you have: they asked to be told. Send **A** as soon as `/buy` is live.
Keep **B** for the day assembled units go on sale (`ASSEMBLED_LAUNCH.md`).

## Getting the list

```
https://datumlaboratories.com/api/waitlist?token=<WAITLIST_TOKEN>
```

returns every signup as JSON (`email`, `ts`, `country`), newest first. If it says
`"truncated": true`, call it again with the `cursor` it returned.

**Sending:** under ~100 addresses, send from your own mailbox (Zoho). Either send
one at a time, or **BCC** in batches of about 25, never in To or CC. Personal
sends from a real inbox land better than a bulk tool, and replies come straight
back to you. Past a few hundred addresses, move to a sender with unsubscribe
handling built in (Buttondown, MailerLite, Resend Broadcasts).

**Every commercial email must carry** (US CAN-SPAM):
- your business name and a **postal address**. A PO box or a registered-agent
  address is fine if you'd rather not publish your home address.
- a clear way to opt out, honoured within 10 business days. "Reply 'unsubscribe'"
  is enough at this size: delete them from the list the same day.
- an honest subject line.

---

## A. The kit is on sale (send now)

**Subject:** Setpoint is on sale: founding batch, 25 kits at $29

> Hi,
>
> You joined the Setpoint list on datumlaboratories.com, so you're hearing this
> first: **the Setpoint DIY kit is on sale today.**
>
> It's a Wi-Fi temperature monitor for a freezer, fridge, server closet or grow
> room. It reports to a free app on your own computer: no cloud, no account, no
> subscription. You get alerts by email or phone (ntfy) when something drifts
> out of range, and the history stays on your machine.
>
> **The first 25 kits are $29** (then $39). Three or more are $33 each. Shipping is
> $6 tracked in the US.
>
> → **https://datumlaboratories.com/buy**
>
> It's a kit: you solder the board (about 20 minutes), then flash it from your
> browser with one click, nothing to install for that. The 18650 cell isn't included (lithium
> shipping rules), so bring one.
>
> **Waiting for an assembled unit instead?** Those go on sale once FCC testing is
> complete. You're still on the list, and you'll hear the day they do.
>
> Questions? Just reply.
>
> TJ Allen
> Datum Laboratories LLC · [postal address]
> *Reply "unsubscribe" and you won't hear from me again.*

---

## B. Assembled units are on sale (send on launch day)

**Subject:** The assembled Setpoint is here

> Hi,
>
> You asked to hear when assembled Setpoint units were ready. **They're on sale
> today:** built, flashed and tested, and FCC-compliant.
>
> - **Setpoint USB**, $59: plugs into USB power and runs indefinitely. For racks,
>   walk-ins, server closets.
> - **Setpoint Battery**, $69: protected rechargeable cell installed; put it
>   anywhere in Wi-Fi range.
>
> Plug it in, join your Wi-Fi from your phone, and it shows up on the free
> dashboard on your own computer. Alerts come by email or straight to your phone.
> No cloud, no account, no monthly fee, ever.
>
> → **https://datumlaboratories.com/buy?sku=setpoint-fixed**
> → **https://datumlaboratories.com/buy?sku=setpoint-portable**
>
> **Running a kitchen or a shop?** I can install and set it up on site. Reply and
> I'll send a quote.
>
> TJ Allen
> Datum Laboratories LLC · [postal address]
> *Reply "unsubscribe" and you won't hear from me again.*

---

Prices in these emails come from `functions/api/_catalog.js`. If you change a
price there, change it here before sending.
