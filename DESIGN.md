# Design notes

## The problem

The tool has to work on dealership sites it has never seen. Most US dealer sites run on a handful of platforms:
- Dealer.com
- DealerOn
- Dealer Inspire
- Team Velocity
- a few others, plus custom builds

Each platform has its own URL patterns and its own way of hiding the inquiry form. Typical cases:
- a button that opens a modal;
- a form inside shadow DOM or an iframe;
- a hidden honeypot field that must stay empty.

Headless browsers are also blocked on about half of these sites.

## Approach

One generic pipeline:

    homepage -> inventory page -> vehicle page -> inquiry form -> fill -> submit -> judge

At each step the page is turned into a snapshot of plain Python data: links, buttons, forms and fields. One JavaScript call per frame does this, and it stamps each element with an id so it can be clicked or filled later. Decisions are then made on that snapshot by scoring it against tables of `(feature, regex, weight)` rules. For example:
- "New Inventory" plus a `/new-inventory/` URL scores high;
- "New Specials" scores negative;
- a VIN in a URL marks a vehicle page.

What I like about this shape:
- **Platform knowledge is data, not branches.** When a new site fails, the fix is usually one rule. There is no new `if dealer_com:` path to write.
- **The decisions can be tested without a browser.** The scoring, form choice, fill plan and confirmation check are pure functions over snapshots, so `test_dealer_lead.py` checks them against URLs and fields copied from real sites.
- **Browser code stays thin.** It navigates, waits, clicks and types. All the judgement is in the pure functions.

## Decisions worth explaining

- **Detecting confirmation.** After submit, only lines of text that weren't on the page before the click count. Plenty of vehicle pages say "Thank you for visiting" all along. The result is `CONFIRMED` when one of these appears:
  - a "we received your request" style message (a bare "Thank you!" counts only if our form disappeared, since any popup can say it);
  - a confirm or thank-you URL;
  - our own name or email echoed back as page text, as AutoFi's deal page does. Typed form values aren't page text.
- **Never a duplicate lead.** The tool watches for outgoing requests that contain our email. Once one has gone out, it never clicks submit again. If the click provably sent nothing, it calls `requestSubmit()` once.
- **Report what happened.** If our data was accepted but the site showed nothing, the outcome is `SUBMITTED`, not `CONFIRMED`. CAPTCHAs and access-denied pages are `BLOCKED`; the tool doesn't attempt them.
- **Try several vehicles.** Some vehicles (in-transit ones, for example) have no inquiry button, so the tool tries up to three before giving up. That was simpler and more reliable than trying to decide up front whether a page is a "real" vehicle page.
- **Stay on the vehicle.** If the vehicle page has no form, the tool only follows links that carry the vehicle's VIN, such as Dealer.com's "Get Today's Price" page. It never falls back to a general contact form.
- **A headed browser by default.** A normal Chrome window gets past Akamai on sites that block headless browsers. It needs no fingerprint tricks, which I didn't want in this tool.

## Things real sites taught me

- Dealer.com lead forms have about 34 inputs counting hidden ones. A guard meant to skip page-wide ASP.NET forms was throwing them away, so the guard now counts only visible inputs.
- Galpin's form (AutoFi) lives in shadow DOM, so the snapshot walks open shadow roots.
- Lead modals often repeat the finance terms ("$347/month, $5,665 down"). That text tripped the "this is a finance calculator" rule, so form context is judged only on its first ~150 characters, where the heading is.
- Team Velocity inventory pages first show model tiles, so the tool goes one level deeper when there are no vehicle links yet.
- A 17-character run inside Dealer.com's 32-character hex page ids looks like a VIN, so VIN matching requires the VIN to stand on its own.
- On one Dealer.com site the only inline form was a "Get it Shipped!" delivery quote. Its heading was outside the `<form>`, so the form's own text just said "get quote". Form context now includes the nearest heading above the form. An inline form only wins outright if that context reads like an inquiry; otherwise the vehicle's buttons are tried first.

## Alternatives I considered

- **Detect the platform, then use per-platform code.** This is precise on known platforms but does nothing for custom sites, and every platform repeats the whole pipeline. I kept the platform patterns as rules in the shared tables instead.
- **Query the page live at every step, with no snapshot.** It needs less code at first, but then none of the decisions can be tested offline.
- **Use an LLM to read the page.** The brief prefers zero LLM calls, and the patterns here are regular enough for rules.
