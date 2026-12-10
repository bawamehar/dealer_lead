# dealer_lead

A command-line tool that submits a new-vehicle inquiry on a dealership website, starting from nothing but the homepage URL.

For each URL it:

1. finds and opens the new-vehicle inventory page,
2. picks a vehicle and opens its vehicle details page (VDP),
3. fills the VDP's inquiry form as **Test Lead** (`test.lead@example.com`, 303-555-0123, zip 80202) and submits it,
4. reports whether the site confirmed the submission.

Nothing is hard-coded per site, and the tool makes no LLM calls. It drives a real browser with Playwright. Each decision is made by scoring the page's links, buttons and form fields against a set of regex rules.

## Setup

You need Python 3.10+ and, ideally, Google Chrome (see "Bot protection" below).

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
```

macOS / Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

## Run

```powershell
.venv\Scripts\python dealer_lead.py https://www.somedealer.com
```

On macOS/Linux use `.venv/bin/python` instead. You can pass several URLs at once. They run one after another, usually 1 to 3 minutes each (4 at most), and a summary prints at the end.

| Option | Effect |
|---|---|
| `--dry-run` | Fill the form but don't click submit. |
| `--headless` | Run without a browser window. Many dealer sites block headless browsers. |

A Chrome window opens and the tool works through the site on its own; nothing needs to be clicked. Output looks like this:

```
== https://www.koonsford.com
  - inventory: https://www.koonsford.com/new-inventory/index.htm (22 vehicle links)
  - vdp: https://www.koonsford.com/new/Ford/2026-Ford-F-150-46f6...htm
  - opened form via "Request More Information"
  - site said: "We have received your information and a representative will contact you shortly..."
  => CONFIRMED (stage SUBMITTED)  screenshot: runs/koonsford.com.png
```

Every run saves a screenshot of the final page to `runs/<host>.png`. Real runs (not `--dry-run`) also add a row to `runs/submissions.xlsx`.

### Outcomes

| Outcome | Meaning |
|---|---|
| `CONFIRMED` | After submit, one of these happened: the site showed a new "we received your request" style message, it went to a confirm/thank-you URL, or it echoed our name or email back as page text. A bare "Thank you!" only counts if the form disappeared. |
| `SUBMITTED` | A request containing our email was accepted (2xx/3xx), but the site showed nothing that confirms it. |
| `REJECTED` | The site showed a validation error, or rejected the request containing our data. |
| `BLOCKED` | The site served an access-denied page or required a CAPTCHA. The tool doesn't try to get around either. |
| `FAILED` | No inventory page, vehicle page or inquiry form was found. The trace shows where it stopped. |

The exit code is 0 only if every URL ends `CONFIRMED` (with `--dry-run`: every URL reached a filled form).

## How it works

Everything is in `dealer_lead.py`. `DESIGN.md` explains why it's built this way.

**Inventory page.** Every homepage link is scored on its text and URL, including links hidden in collapsed menus.
- High scores: "New Inventory", `/new-inventory/`, `searchnew.aspx`, `/inventory/new`.
- Penalised: "New Specials", "Like New", "Reserve" and model-research pages.
- If nothing qualifies, it tries six common inventory paths.

A page only counts as a listing once vehicle links show up on it. Listings render with JavaScript, so the tool scrolls and waits for them.

**Vehicle page.** Vehicle links are recognised by URL shape: a VIN, `/viewdetails/`, `/detail/`, or Dealer.com's `/new/Make/YYYY-...htm`. If the listing only shows model tiles (for example `/inventory/new/toyota/rav4`), the tool goes one level deeper. It tries up to three vehicles until one has an inquiry form.

**Inquiry form.** The tool tries these in order:
1. an inquiry form already on the page, if its heading reads like one ("Check Availability", "Email Me The Best Price");
2. buttons like "Confirm Availability", "Get ePrice", "I'm Interested" or "Text Me a Quote", clicked until a form appears;
3. an untitled form on the page;
4. a link for this specific vehicle, meaning one with its VIN in the URL, such as a "Get Today's Price" page.

It never falls back to a general contact page. If the form ends up on a different page than the vehicle page, the output says so on a `form was on:` line. It finds forms inside iframes, inside shadow DOM, and on sites that don't use `<form>` tags. Email-a-friend, search, trade-in, finance and shipping-quote forms are skipped.

**Filling.** Each field is classified as first, last or full name, email, phone, zip, comments, preferred contact method, or consent. Honeypot fields, hidden inputs, and anything asking for a password, SSN, card number or date of birth are left alone.

**Submitting.** The tool clicks submit once, then watches the page for up to 20 seconds.
- Only text that appears after the click counts. Many vehicle pages already contain "Thank you for visiting".
- It tracks outgoing requests that contain our email (ignoring analytics trackers), so it never submits twice. If the click sent nothing at all, it calls `requestSubmit()` once.

## How I tested it

**1. Offline checks.** `python test_dealer_lead.py` runs without a browser or network. It covers the link, field and form scoring and the confirmation logic. The inputs are URLs, fields and page text copied from real dealer sites.

**2. Dry runs on 15 dealer sites.** These span the main dealer website platforms: Dealer.com, DealerOn, Dealer Inspire, Team Velocity and custom builds. I checked the screenshots to confirm the right form was found and filled correctly. 13 of 15 reached a filled inquiry form:

| Site | Platform | Result |
|---|---|---|
| longotoyota.com | DealerOn | form via "Confirm Availability" |
| bmwofsterling.com | DealerOn | form via "Get Your EPrice" |
| rjchevrolet.com | DealerOn | form via "Confirm Availability" |
| koonsford.com | Dealer.com | form via "Request More Information" |
| libertyford.com | Dealer.com | form via "Check Availability" |
| mbofwalnutcreek.com | Dealer.com | form via "Get Today's Price" |
| toyotaofdallas.com | Dealer.com + Roadster Express | form on the dealer's price page for that VIN. That page needs a CAPTCHA, so a real run ends `BLOCKED`. |
| toyotaofrichardson.com | Dealer.com + Roadster Express | same as Toyota of Dallas |
| pagetoyota.com | Team Velocity | model tiles, then form via "Get Today's Price" |
| kiaofirvine.com | Team Velocity | form via "Text Me a Quote" |
| findlaytoyota.com | Dealer Inspire style | inline "Email Me The Best Price" form |
| chapmanfordaz.com | custom | inline form; its hidden `website` honeypot left empty |
| galpin.com | custom + AutoFi | form via "I'm Interested" (the form is in shadow DOM) |
| planethonda.com | Team Velocity | `BLOCKED`: Akamai "Access Denied" after many repeat visits that day |
| fordofmontebello.com | Dealer.com + Matador | `FAILED`: the only inquiry option is a chat bot |

**3. Real submissions to 12 of those sites.** 9 of 12 were confirmed by the site. Every submission is in `runs/submissions.xlsx`.

| Site | Result | What the site showed |
|---|---|---|
| longotoyota.com | CONFIRMED | "Thank You!" |
| rjchevrolet.com | CONFIRMED | "Thank You!" |
| bmwofsterling.com | CONFIRMED | "We have received your information and a representative will contact you shortly..." |
| koonsford.com | CONFIRMED | "We have received your information and a representative will contact you shortly..." |
| mbofwalnutcreek.com | CONFIRMED | "We have received your information and a representative will contact you shortly." |
| pagetoyota.com | CONFIRMED | "Your request has been sent" |
| kiaofirvine.com | CONFIRMED | "Thank you, your information has been received..." |
| findlaytoyota.com | CONFIRMED | "Thank you for your request! A member of our team will be in contact" |
| chapmanfordaz.com | CONFIRMED | "Thank you for contacting us. Your form has been received..." |
| galpin.com | SUBMITTED | Request accepted (HTTP 200); the page changed to a "TEST LEAD'S DEAL" screen with no thank-you text |
| libertyford.com | SUBMITTED | Request accepted (HTTP 200); a text-message consent popup covered whatever came next |
| toyotaofrichardson.com | REJECTED | "Please complete the security challenge." |

**4. Dry runs on 3 sites not used during development:** ricart.com (DealerOn), carlblack.com (Dealer Inspire) and larryhmillertoyota.com (Dealer.com).
- The first two found and filled the "Confirm Availability" form.
- Larry H. Miller filled the wrong form, a "Get it Shipped!" delivery quote form that was on the page. Its heading sits outside the `<form>` element, so the tool didn't see the heading. The tool now reads a form's nearby heading and skips shipping forms. With that fix it opens "Check Availability" instead. The 13 sites above that reached a form still do, via the same buttons.

Several rules were changed after the real submissions. I didn't re-submit to the same dealers, because each re-submission is another real lead in their inbox.
- Galpin's echo of our name now counts as `CONFIRMED`.
- The security-challenge message now reports as `BLOCKED`.
- Opt-out checkboxes ("No, I do not want SMS...") are no longer ticked.
- A bare "Thank you!" now counts only if the form disappeared. Longo Toyota's saved screenshot shows its form replaced by "Thank You! A Longo representative will contact you shortly.", which still counts. RJ Chevrolet uses the same DealerOn form, but its post-submit screenshot was overwritten by later dry runs.

I didn't send these sites another real lead. The offline tests cover each change, and the dry runs show the forms are still found and filled.

## Submission log

`runs/submissions.xlsx` gets one row per real (non-dry) run. Each row has:
- the time, homepage, outcome and what the site said;
- the inventory, vehicle and form page URLs;
- every field filled, with its label and value;
- the contact details used, and the full trace.

If the workbook is open in Excel during a run, the row is skipped with a warning. The first 12 rows were added from the run logs before field-level logging existed, so their field column says so.

## Known limitations

- **Bot protection.** Headless Chromium gets blocked by Akamai on roughly half of dealer sites, so the tool opens a normal Chrome window by default. If Chrome or a display isn't available, it falls back to bundled Chromium and then to headless mode, and says so in the trace. It doesn't fake browser fingerprints or solve CAPTCHAs. Running repeatedly against one site from one IP can trigger rate limiting, which is what happened with Planet Honda.
- **Chat-only sites.** If the only way to inquire is a chat bot (Matador, Gubagoo and similar), the result is `FAILED`.
- **No visible confirmation.** Some sites take the lead but don't say so. Those are reported as `SUBMITTED`, not `CONFIRMED`.
- **Invisible reCAPTCHA.** Dealer.com forms run reCAPTCHA Enterprise in the background. It may quietly score an automated browser low, and that can't be seen from the client.
- **Phone validation.** Some forms reject 555 numbers. The phone is set in `Contact` at the top of `dealer_lead.py`.
- **Consent boxes.** Consent/TCPA boxes are ticked because many forms require them. Opt-out boxes are never ticked.
- **Real leads.** Every run without `--dry-run` sends a real lead to the dealership.
