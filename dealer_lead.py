"""dealer_lead.py - submit a "Test Lead" inquiry about a new vehicle on any dealership website.

    python dealer_lead.py https://www.somedealer.com [more urls ...] [--dry-run] [--headless]

One module, one generic heuristic pipeline, zero LLM calls:
    homepage -> new-inventory listing -> vehicle details page (VDP) -> lead form -> submit -> judge
Every decision is `_score(features, RULES)` over a parsed page snapshot. Site/platform knowledge
lives in the rule tables below, not in per-platform code branches.

Invariants:
  - Never fills a honeypot, password, card, SSN or date-of-birth field, or an email-a-friend form.
  - Once a request carrying our email has been sent, submit is never clicked again (no double lead).
  - CONFIRMED requires an explicit site signal (thank-you URL or new thank-you text). Never inferred.
  - Access-denied pages and CAPTCHA challenges are reported as BLOCKED, never solved or evaded.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit

__all__ = ["run", "log_report", "Report", "Outcome", "Stage", "Contact", "TEST_CONTACT", "main"]


# --- Public API --------------------------------------------------------------

class Outcome(Enum):
    CONFIRMED = "confirmed"              # site showed a thank-you URL or new thank-you text
    SUBMITTED_UNCONFIRMED = "submitted"  # our data was sent (request seen), but no explicit confirmation
    REJECTED = "rejected"                # site showed validation errors after submit
    BLOCKED = "blocked"                  # access denied / CAPTCHA challenge
    FAILED = "failed"                    # could not reach a submittable form (see Report.stage)
    DRY_RUN = "dry_run"                  # form filled, submit deliberately not clicked


class Stage(Enum):
    HOME = 1
    INVENTORY = 2
    VDP = 3
    FORM = 4
    SUBMITTED = 5


@dataclass(frozen=True)
class Contact:
    first: str = "Test"
    last: str = "Lead"
    email: str = "test.lead@example.com"
    phone: str = "3035550123"            # digits only; masked inputs format it themselves
    zip: str = "80202"
    comment: str = "Test inquiry about this vehicle - please disregard."

    @property
    def full_name(self) -> str:
        return f"{self.first} {self.last}"


TEST_CONTACT = Contact()


@dataclass(frozen=True)
class Report:
    url: str
    outcome: Outcome
    stage: Stage                         # furthest stage reached
    inventory_url: str | None
    vdp_url: str | None
    evidence: tuple[str, ...]            # human-readable trace
    screenshot: Path | None
    form_url: str | None = None          # page the form was submitted on (usually the VDP)
    fields: tuple[tuple[str, str], ...] = ()   # (field label, value) actually entered


# --- Rule tables -------------------------------------------------------------
# All site/platform knowledge lives here. A rule is (feature key, regex, weight).

@dataclass(frozen=True)
class _Rule:
    on: str
    pattern: re.Pattern[str]
    weight: float


def _r(on: str, rx: str, w: float) -> _Rule:
    return _Rule(on, re.compile(rx, re.I), w)


_VIN = r"(?<![A-Za-z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])"   # standalone, so 32-char hex ids don't match
_VIN_RX = re.compile(_VIN, re.I)

_INVENTORY_LINK = (
    _r("text", r"^\s*(shop |search |browse |view (all )?)?new( \w+)?( vehicles| inventory| cars| trucks)?\s*$", 5),
    _r("text", r"new (vehicle )?inventory|new vehicles|search new|shop new|browse new|new cars", 4),
    _r("href", r"new-inventory|searchnew\.aspx|new-vehicles|inventory/new|search/new|/new/?$|new-cars|/new-[a-z]+-dealer|condition=new|type=new", 4),
    _r("href", r"inventory|search", 1),
    _r("text", r"special|offer|incentive|lease|reserve|like new|research|compare|build|order|used|pre-?owned|certified|financ|service|parts|coupon|model|showroom|arriv|transit", -6),
    _r("href", r"special|offer|incentive|research|review|/20\d\d-[a-z0-9-]+\.html?$|used|pre-?owned|certified|showroom|in-transit", -5),
)

# Scored on the href alone, so it doubles as "is this URL a VDP?" (>= _VDP_STRONG) vs a model-tile
# listing worth descending into (>= _VDP_TILE).
_VDP_URL = (
    _r("href", _VIN, 6),
    _r("href", r"/(vehicle-?details?|viewdetails|detail|vdp)/", 4),
    _r("href", r"/new/[^/]+/20\d\d-[^/]+\.htm", 4),              # /new/Toyota/2027-Toyota-Corolla-<hash>.htm
    _r("href", r"/new[-/]", 1),
    _r("href", r"(19|20)\d\d[-/]", 1),
    _r("href", r"review|research|special|protection|financ|credit|trade|compare|build|blog|service|parts|incentive|showroom|lease", -6),
    _r("href", r"\bused\b|pre-?owned|certified|\bcpo\b", -4),
    _r("href", r"inventory/new/[^/?]+/[^/?]+", 3),               # model tile: /inventory/new/toyota/rav4
)
_VDP_STRONG, _VDP_TILE = 5.0, 3.0

_CTA = (
    _r("text", r"(confirm|check) availability|is (it|this) (still )?available", 5),
    _r("text", r"e-?price|(get|see|unlock|reveal|request) (a |your |the |today'?s |our )?(best |internet |sale |e-?|instant |final )?price|unlock|\bquote\b", 4),
    _r("text", r"ask (a )?question|request (more )?info|contact (us|dealer|seller)|get more info|inquire|i'?m interested|send (a )?message|email (us|dealer)", 4),
    _r("text", r"test drive", 2),
    _r("href", _VIN, 2),                                          # vehicle-specific link (e.g. price-unlock page)
    _r("text", r"trade|payment|financ|credit|pre-?qual|chat|text us|\bcall\b|directions|share|print|save|compare|friend|sticker|window|carfax|apply|calculat", -6),
)

_INQUIRY_CTX = r"availability|question|inquir|contact|interest|price|quote|request|more info|lead|message"
_DECOY_CTX = (r"search|friend|share|newsletter|subscribe|trade|apprais|payment|calculat|\bapr\b|down payment|credit"
              r"|financ|pre-?qual|log ?in|sign in|review|careers?|resume|\bship(ping|ped)?\b")
_FORM_CTX = (_r("ctx", _INQUIRY_CTX, 2), _r("ctx", _DECOY_CTX, -5))

# Specific to a lead being received: counts on its own.
_CONFIRM_TEXT = re.compile(
    r"has been (sent|submitted|received)|successfully (sent|submitted|received)|(we|we've|we have) received"
    r"|(we('ll| will)|someone will|representative will) (be in touch|contact you|reach out|get back)"
    r"|request (was |has been )?(sent|submitted|received)|submission (was )?(successful|received)"
    r"|thank(s| you) for (your |the )?(request|inquiry|interest|submission|message|contacting|reaching out|submitting)", re.I)
# A bare "Thank you!" could be any popup, so it counts only once our form has disappeared.
_THANKS = re.compile(r"\bthank(s| you)\b(?!.{0,20}visit)", re.I)
_CONFIRM_URL = re.compile(r"confirm|thank|success", re.I)
_ERROR_TEXT = re.compile(
    r"is required|required field|please (enter|provide|select|correct|fill|complete)|is (invalid|not valid)"
    r"|invalid (email|phone|number|zip)|must be (a )?valid|an error (occurred|has occurred)|error (submitting|sending)"
    r"|failed to (send|submit)", re.I)
_BLOCK_TEXT = re.compile(
    r"access denied|pardon our interruption|verify you are (a )?human|are you a robot|request blocked|403 forbidden"
    r"|checking your browser|attention required|security challenge|complete the (captcha|challenge)", re.I)
_CAPTCHA_FRAME = re.compile(r"recaptcha/(api2|enterprise)/bframe|hcaptcha\.com/.*(challenge|frame=challenge)", re.I)
_DISMISS = re.compile(r"^(×|✕|x|close|no,? thanks?|not now|maybe later|dismiss|skip)$|^(decline|reject|deny)\b", re.I)
_CAPTCHA_WIDGET = re.compile(r"challenges\.cloudflare\.com/.*turnstile|recaptcha/(api2|enterprise)/anchor|hcaptcha\.com", re.I)
_IGNORE_FRAME_URL = re.compile(
    r"drivecentric|gubagoo|carnow|livechat|podium|activengage|recaptcha|hcaptcha|turnstile|challenges\.cloudflare"
    r"|facebook|google|doubleclick|youtube|vimeo|roadster|maps", re.I)
_ANALYTICS_HOST = re.compile(r"google-analytics|googletagmanager|doubleclick|facebook|segment\.|hotjar|clarity\.ms"
                             r"|adsrvr|bing\.com|tiktok|esm1\.net|autoid", re.I)
_FALLBACK_INVENTORY_PATHS = ("/new-inventory/index.htm", "/searchnew.aspx", "/new-vehicles/",
                             "/inventory/new", "/search/new", "/new-inventory/")


class _Role(Enum):
    FIRST = "first"; LAST = "last"; FULL_NAME = "full_name"; EMAIL = "email"; PHONE = "phone"
    ZIP = "zip"; COMMENT = "comment"; CONSENT = "consent"; PREFERRED = "preferred"
    HONEYPOT = "honeypot"; FORBIDDEN = "forbidden"; FRIEND = "friend"; OTHER = "other"


# Text-like fields: first match wins, so order is the logic (e.g. FULL before FIRST for
# "First and Last Name", FIRST/LAST before the bare "name" rule).
_TEXT_ROLES = (
    (_Role.HONEYPOT, re.compile(r"website|\burl\b|honey|\bhp_|leave.?(this )?blank|\bfax\b|company", re.I)),
    (_Role.FORBIDDEN, re.compile(r"ssn|social security|card.?num|cvv|birth|\bdob\b|password|license", re.I)),
    (_Role.FRIEND, re.compile(r"friend|recipient|to.?email", re.I)),
    (_Role.EMAIL, re.compile(r"e-?mail", re.I)),
    (_Role.PHONE, re.compile(r"phone|mobile|cell|\btel\b", re.I)),
    (_Role.ZIP, re.compile(r"zip|postal", re.I)),
    (_Role.FULL_NAME, re.compile(r"first.{0,6}(and|&).{0,6}last|full.?name|your name", re.I)),
    (_Role.FIRST, re.compile(r"first|fname|given", re.I)),
    (_Role.LAST, re.compile(r"last|lname|surname|family", re.I)),
    (_Role.FULL_NAME, re.compile(r"\bname\b", re.I)),
    (_Role.COMMENT, re.compile(r"comment|message|question|notes?\b|inquiry", re.I)),
)
_CONSENT = re.compile(r"consent|agree|tcpa|terms|authori[sz]e|by checking", re.I)
_OPT_OUT = re.compile(r"\bno\b|do not|don'?t|opt.?out|unsubscribe", re.I)
_PREFERRED = re.compile(r"prefer|contact.?method|best way|how .*contact", re.I)
_PLACEHOLDER_OPTION = re.compile(r"^\s*$|select|choose|please|--|^\s*-", re.I)
_TEXTY = {"", "text", "email", "tel", "number"}


# --- Page snapshot -----------------------------------------------------------
# One evaluate(_SNAPSHOT_JS) per frame parses the DOM into these frozen types. JS stamps every
# reported element with a stable data-dl id; a handle is (frame index, data-dl).

_Handle = tuple[int, str]


@dataclass(frozen=True)
class _Link:
    href: str
    text: str


@dataclass(frozen=True)
class _Button:
    handle: _Handle
    text: str
    href: str | None                     # set when clicking would navigate away from the page


@dataclass(frozen=True)
class _Field:
    handle: _Handle
    tag: str
    type: str
    attrs: str                           # name + id + label + placeholder + aria-label + autocomplete
    required: bool
    visible: bool
    group: str                           # input name (radio groups)
    options: tuple[str, ...] = ()        # select option texts
    display: str = ""                    # human label for the submission log


@dataclass(frozen=True)
class _Form:
    handle: _Handle
    fields: tuple[_Field, ...]
    ctx: str
    submit: _Handle | None
    is_form_tag: bool


@dataclass(frozen=True)
class _Snapshot:
    url: str
    title: str
    text_lines: frozenset[str]
    links: tuple[_Link, ...]
    buttons: tuple[_Button, ...]
    forms: tuple[_Form, ...]


_SNAPSHOT_JS = r"""(isMain) => {
  window.__dl = window.__dl || 0;
  const roots = [document];                       // open shadow roots too (web-component lead forms)
  for (let i = 0; i < roots.length; i++)
    for (const el of roots[i].querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
  const all = sel => roots.flatMap(r => [...r.querySelectorAll(sel)]);
  const tag = el => el.dataset.dl || (el.dataset.dl = 'd' + (++window.__dl));
  const vis = el => {
    if (el.checkVisibility && !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1 && r.right > 0 && r.bottom > -3000 && r.left < innerWidth + 1000;
  };
  const txt = el => (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').replace(/\s+/g, ' ').trim();
  const labelOf = el => {
    let t = [...(el.labels || [])].map(l => l.innerText).join(' ');
    for (const id of (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)) {
      const x = document.getElementById(id); if (x) t += ' ' + x.innerText;
    }
    if (!t.trim()) {
      const p = el.parentElement;
      if (p && p.querySelectorAll('input,select,textarea').length === 1)
        t = (p.innerText || '').replace(el.tagName === 'SELECT' ? el.innerText : '', '');
    }
    return t.slice(0, 120);
  };
  const FIELDS = 'input:not([type=hidden]),select,textarea';
  const container = el => {
    const f = el.closest('form');
    if (f && f.querySelectorAll(FIELDS).length <= 25) return f;   // ASP.NET page-wide forms fall through
    for (let c = el.parentElement; c && c !== document.body && c !== f; c = c.parentElement)
      if (c.querySelector('button,input[type=submit],[role=button]') && c.querySelectorAll(FIELDS).length >= 2) return c;
    return f;
  };
  const SUBMITISH = /submit|send|request|get|confirm|check|contact|inquir|continue|done|unlock|go\b/i;
  const NOT_SUBMIT = /cancel|close|reset|back|search|clear|previous/i;
  const groups = new Map();
  for (const el of all(FIELDS)) {
    const type = (el.type || '').toLowerCase();
    if (['submit', 'button', 'image', 'reset', 'file', 'search'].includes(type)) continue;
    const c = container(el); if (!c) continue;
    if (!groups.has(c)) groups.set(c, []);
    const label = labelOf(el);
    groups.get(c).push({
      dl: tag(el), tag: el.tagName.toLowerCase(), type: el.tagName === 'INPUT' ? type : '',
      attrs: [el.name, el.id, label, el.placeholder, el.getAttribute('aria-label'), el.autocomplete].join(' ').toLowerCase(),
      required: !!(el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(label)),
      visible: vis(el), group: el.name || '',
      display: (label.trim() || el.placeholder || el.getAttribute('aria-label') || el.name || el.id || '').replace(/\s+/g, ' ').replace(/^[\s*]+|[\s:*]+$/g, '').slice(0, 40),
      options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()) : [],
    });
  }
  const HEADS = 'h1,h2,h3,h4,h5,legend';
  const heading = c => {                 // a form's title often sits just outside the <form>
    if (c.querySelector(HEADS)) return '';
    for (let p = c.parentElement, i = 0; p && i < 3; p = p.parentElement, i++) {
      const h = [...p.querySelectorAll(HEADS)].filter(h => h.compareDocumentPosition(c) & Node.DOCUMENT_POSITION_FOLLOWING).pop();
      if (h) return txt(h);
    }
    return '';
  };
  const forms = [];
  for (const [c, fields] of groups) {
    if (!fields.some(f => f.visible)) continue;
    const btns = [...c.querySelectorAll('button,input[type=submit],input[type=button],[role=button],a')].filter(vis);
    const sub = btns.find(b => (b.type === 'submit' || SUBMITISH.test(txt(b))) && !NOT_SUBMIT.test(txt(b)));
    const dlg = c.closest('[role=dialog],[class*=modal],[class*=dialog]');
    forms.push({dl: tag(c), fields, submit: sub ? tag(sub) : null, isForm: c.tagName === 'FORM',
      // heading-sized text only: lead modals often recap price/finance terms further down
      ctx: [c.id, typeof c.className === 'string' ? c.className : '', c.getAttribute('action'), dlg ? '' : heading(c), (dlg || c).innerText.slice(0, 150)].join(' ')});
  }
  const here = location.href.split('#')[0];
  const navHref = b => {
    const h = b.tagName === 'A' ? (b.getAttribute('href') || '') : '';
    return h && !h.startsWith('#') && !h.startsWith('javascript') && b.href.split('#')[0] !== here ? b.href : null;
  };
  const buttons = all('button,a,[role=button],input[type=button]')
    .filter(b => { const t = txt(b); return t.length > 1 && t.length < 60 && vis(b); })
    .map(b => ({dl: tag(b), text: txt(b), href: navHref(b)}));
  const links = isMain ? [...document.querySelectorAll('a[href]')].filter(a => a.href.startsWith('http'))
      .map(a => ({href: a.href, text: txt(a).slice(0, 80)})) : [];
  const text = [document.body, ...roots.slice(1).flatMap(r => [...r.children])].map(e => (e && e.innerText) || '').join('\n');
  const lines = text.split('\n').map(s => s.trim()).filter(s => s.length > 2 && s.length < 300);
  return {url: location.href, title: document.title, lines, links, buttons, forms};
}"""


# --- Heuristics (pure, no browser) -------------------------------------------

def _score(features: dict[str, str], rules) -> float:
    return sum(r.weight for r in rules if r.pattern.search(features.get(r.on, "")))


def _vdp_score(href: str) -> float:
    return _score({"href": href}, _VDP_URL)


def _same_site(href: str, home_host: str) -> bool:
    host = (urlsplit(href).hostname or "").removeprefix("www.")
    return host == home_host or host.endswith("." + home_host)


def _rank_inventory_links(snap: _Snapshot, home_host: str) -> list[str]:
    here = snap.url.split("#")[0]
    scored = {}
    for l in snap.links:
        href = l.href.split("#")[0]
        if href == here or not _same_site(href, home_host):
            continue
        s = _score({"text": l.text, "href": href}, _INVENTORY_LINK)
        if s >= 3:
            scored[href] = max(s, scored.get(href, s))
    return sorted(scored, key=lambda h: -scored[h])   # stable: ties keep document order


def _rank_vdp_links(snap: _Snapshot, home_host: str) -> tuple[list[str], list[str]]:
    """(strong VDP URLs, model-tile listing URLs), best first, deduped by path."""
    here, seen, strong, tiles = urlsplit(snap.url).path, set(), [], []
    for l in snap.links:
        p = urlsplit(l.href)
        if p.path == here or p.path in seen or (p.hostname or "").removeprefix("www.") != home_host:
            continue
        s = _vdp_score(l.href)
        if s >= _VDP_STRONG:
            strong.append((s, l.href)); seen.add(p.path)
        elif s >= _VDP_TILE:
            tiles.append(l.href); seen.add(p.path)
    return [h for _, h in sorted(strong, key=lambda t: -t[0])], tiles


def _role(f: _Field) -> _Role:
    if f.type == "password":
        return _Role.FORBIDDEN
    if f.type == "checkbox":
        return _Role.CONSENT if _CONSENT.search(f.attrs) and not _OPT_OUT.search(f.attrs) else _Role.OTHER
    if f.type == "radio":
        return _Role.OTHER
    if not f.visible:                    # invisible text inputs on a visible form are honeypots
        return _Role.HONEYPOT
    if f.tag == "select":
        return _Role.PREFERRED if _PREFERRED.search(f.attrs) else _Role.OTHER
    if f.type == "email":
        return _Role.EMAIL
    if f.type == "tel":
        return _Role.PHONE
    if f.tag == "textarea":
        return _Role.COMMENT
    if f.type not in _TEXTY:
        return _Role.OTHER
    return next((role for role, rx in _TEXT_ROLES if rx.search(f.attrs)), _Role.OTHER)


def _ctx_score(form: _Form) -> float:
    """> 0 reads like an inquiry, < 0 like search/finance/trade-in/shipping, 0 says nothing."""
    return _score({"ctx": form.ctx}, _FORM_CTX)


def _choose_form(snap: _Snapshot) -> _Form | None:
    best, best_score = None, 4.0
    for form in snap.forms:
        visible = [f for f in form.fields if f.visible]
        roles = {_role(f) for f in visible}
        if (_Role.FRIEND in roles or _Role.FORBIDDEN in roles or not roles & {_Role.EMAIL, _Role.PHONE}
                or not roles & {_Role.FIRST, _Role.FULL_NAME} or not 2 < len(visible) <= 16):
            continue
        cov = (3 * (_Role.EMAIL in roles) + 2 * (_Role.PHONE in roles) + 2 + (_Role.LAST in roles) + (_Role.COMMENT in roles)
               + (form.submit is not None))
        s = cov + _ctx_score(form)
        if s > best_score:
            best, best_score = form, s
    return best


class _Act(Enum):
    FILL = "fill"
    SELECT = "select"                    # value = option index
    CHECK = "check"


@dataclass(frozen=True)
class _Step:
    handle: _Handle
    act: _Act
    value: str = ""


def _option_index(options: tuple[str, ...], prefer: re.Pattern[str] | None = None) -> int | None:
    real = [i for i, o in enumerate(options) if not _PLACEHOLDER_OPTION.search(o)]
    if prefer:
        real = [i for i in real if prefer.search(options[i])] or real
    return real[0] if real else None


def _plan_fill(form: _Form, c: Contact) -> list[_Step]:
    """Form + contact -> DOM actions. Pure. Never targets HONEYPOT/FORBIDDEN/FRIEND fields."""
    values = {_Role.FIRST: c.first, _Role.LAST: c.last, _Role.FULL_NAME: c.full_name, _Role.EMAIL: c.email,
              _Role.PHONE: c.phone, _Role.ZIP: c.zip, _Role.COMMENT: c.comment}
    roles = [(f, _role(f)) for f in form.fields]
    split_name = {_Role.FIRST, _Role.LAST} <= {r for _, r in roles}
    steps, radio_groups = [], set()
    for f, r in roles:
        if r in (_Role.HONEYPOT, _Role.FORBIDDEN, _Role.FRIEND) or (r is _Role.FULL_NAME and split_name):
            continue
        if r in values:
            steps.append(_Step(f.handle, _Act.FILL, values[r]))
        elif r is _Role.CONSENT:
            steps.append(_Step(f.handle, _Act.CHECK))
        elif r is _Role.PREFERRED or (f.tag == "select" and f.required):
            i = _option_index(f.options, re.compile(r"e-?mail", re.I) if r is _Role.PREFERRED else None)
            if i is not None:
                steps.append(_Step(f.handle, _Act.SELECT, str(i)))
        elif f.required and f.type == "radio" and f.group not in radio_groups:
            radio_groups.add(f.group)
            steps.append(_Step(f.handle, _Act.CHECK))
        elif f.required and f.type == "checkbox":
            steps.append(_Step(f.handle, _Act.CHECK))
        elif f.required and f.visible and f.type in _TEXTY and f.tag != "select":
            steps.append(_Step(f.handle, _Act.FILL, "Test"))
    return steps


def _judge(before: _Snapshot, after: _Snapshot, contact: Contact = TEST_CONTACT,
           form_gone: bool = False) -> tuple[Outcome, str] | None:
    """Explicit site signal after submit, or None. Only NEW text counts: many VDPs already say "Thank you"."""
    if after.url != before.url and _CONFIRM_URL.search(after.url) and not _CONFIRM_URL.search(before.url):
        return Outcome.CONFIRMED, f"navigated to {after.url}"
    new = after.text_lines - before.text_lines
    if hit := next((l for l in new if _CONFIRM_TEXT.search(l)), None):
        return Outcome.CONFIRMED, f'site said: "{hit[:120]}"'
    if form_gone and (hit := next((l for l in new if _THANKS.search(l)), None)):
        return Outcome.CONFIRMED, f'form replaced by: "{hit[:120]}"'
    if hit := next((l for l in new if _BLOCK_TEXT.search(l)), None):
        return Outcome.BLOCKED, f'site said: "{hit[:120]}"'
    # typed values are not page text, so our name/email appearing as text means the site accepted and echoed it
    echo = (contact.full_name.lower(), contact.email.lower())
    if hit := next((l for l in new if any(e in l.lower() for e in echo)), None):
        return Outcome.CONFIRMED, f'site echoed our details: "{hit[:120]}"'
    if hit := next((l for l in new if _ERROR_TEXT.search(l)), None):
        return Outcome.REJECTED, f'site said: "{hit[:120]}"'
    return None


# --- Browser driving ---------------------------------------------------------

class _StepFailed(Exception):
    pass


class _Blocked(Exception):
    pass


@dataclass
class _Ctx:
    page: object
    deadline: float
    home_host: str
    contact: Contact
    frames: list = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    stage: Stage = Stage.HOME
    sent_our_data: list[int] = field(default_factory=list)   # statuses of requests that carried our email
    filled: list[tuple[str, str]] = field(default_factory=list)   # (field label, value) actually entered

    def note(self, msg: str) -> None:
        self.evidence.append(msg)
        print(f"  - {msg}", flush=True)

    def left(self) -> float:
        return self.deadline - time.monotonic()


def _snapshot(ctx: _Ctx) -> _Snapshot:
    page = ctx.page
    frames = [page.main_frame] + [f for f in page.frames if f is not page.main_frame
                                  and not _IGNORE_FRAME_URL.search(f.url)]
    ctx.frames = frames
    lines, links, buttons, forms, url, title = set(), [], [], [], page.url, ""
    for i, fr in enumerate(frames):
        try:
            d = fr.evaluate(_SNAPSHOT_JS, i == 0)
        except Exception:
            if i == 0:                   # main frame mid-navigation: wait and retry once
                page.wait_for_timeout(1500)
                try:
                    d = fr.evaluate(_SNAPSHOT_JS, True)
                except Exception:
                    continue
            else:
                continue
        if i == 0:
            url, title = d["url"], d["title"]
            links = [_Link(l["href"], l["text"]) for l in d["links"]]
        lines.update(d["lines"])
        buttons += [_Button((i, b["dl"]), b["text"], b["href"]) for b in d["buttons"]]
        for f in d["forms"]:
            fields = tuple(_Field((i, x["dl"]), x["tag"], x["type"], x["attrs"], x["required"], x["visible"],
                                  x["group"], tuple(x["options"]), x["display"]) for x in f["fields"])
            forms.append(_Form((i, f["dl"]), fields, f["ctx"].lower(),
                               (i, f["submit"]) if f["submit"] else None, f["isForm"]))
    return _Snapshot(url, title, frozenset(lines), tuple(links), tuple(buttons), tuple(forms))


def _loc(ctx: _Ctx, h: _Handle):
    return ctx.frames[h[0]].locator(f'[data-dl="{h[1]}"]').first


def _blocked_reason(ctx: _Ctx, snap: _Snapshot) -> str | None:
    sparse = len(snap.text_lines) < 40   # bot walls are near-empty pages; don't scan full VDP text
    if _BLOCK_TEXT.search(" ".join([snap.title, *(snap.text_lines if sparse else ())])):
        return f"blocked page: {snap.title!r}"
    for fr in ctx.page.frames:
        if _CAPTCHA_FRAME.search(fr.url):
            try:
                box = fr.frame_element().bounding_box()
                if box and box["height"] > 100:
                    return "visible CAPTCHA challenge"
            except Exception:
                pass
    return None


def _captcha_widget(ctx: _Ctx) -> bool:
    """A visible interactive CAPTCHA (Turnstile / reCAPTCHA v2 checkbox / hCaptcha) is on the page."""
    for fr in ctx.page.frames:
        if _CAPTCHA_WIDGET.search(fr.url) and "size=invisible" not in fr.url:
            try:
                box = fr.frame_element().bounding_box()
                if box and box["width"] > 60 and box["height"] > 40:
                    return True
            except Exception:
                pass
    return False


def _dismiss_overlays(ctx: _Ctx, snap: _Snapshot) -> None:
    """Close promo popups/cookie banners, preferring least-consent buttons. Best effort."""
    for b in snap.buttons:
        if _DISMISS.match(b.text):
            try:
                _loc(ctx, b.handle).click(timeout=1500)
                ctx.page.wait_for_timeout(500)
            except Exception:
                pass


def _goto(ctx: _Ctx, url: str, settle_ms: int = 2500) -> _Snapshot | None:
    """Navigate; None if the page errored (4xx/5xx/timeout). Raises _Blocked on bot walls."""
    try:
        resp = ctx.page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:
        ctx.note(f"could not load {url}: {str(e).splitlines()[0][:100]}")
        return None
    ctx.page.wait_for_timeout(settle_ms)
    snap = _snapshot(ctx)
    if reason := _blocked_reason(ctx, snap):
        raise _Blocked(reason)
    if resp is not None and resp.status >= 400:
        ctx.note(f"HTTP {resp.status} at {url}")
        return None
    _dismiss_overlays(ctx, snap)
    return snap


def _wait_for_listing(ctx: _Ctx, max_s: float = 15) -> tuple[_Snapshot, list[str], list[str]]:
    """Listings render with JS: poll (scrolling) until VDP links appear or time runs out."""
    end = time.monotonic() + min(max_s, max(ctx.left(), 1))
    while True:
        snap = _snapshot(ctx)
        strong, tiles = _rank_vdp_links(snap, ctx.home_host)
        if strong or time.monotonic() > end:
            return snap, strong, tiles
        ctx.page.mouse.wheel(0, 2500)
        ctx.page.wait_for_timeout(1500)


def _find_inventory(ctx: _Ctx, home: _Snapshot) -> tuple[_Snapshot, list[str], list[str]]:
    ranked = _rank_inventory_links(home, ctx.home_host)[:4]
    origin = f"{urlsplit(home.url).scheme}://{urlsplit(home.url).netloc}"
    fallbacks = [origin + p for p in _FALLBACK_INVENTORY_PATHS if origin + p not in ranked]
    tile_only = None
    for href in ranked + fallbacks:
        if ctx.left() < 60:
            break
        if not _goto(ctx, href):
            continue
        snap, strong, tiles = _wait_for_listing(ctx)
        if strong:
            ctx.note(f"inventory: {snap.url} ({len(strong)} vehicle links)")
            return snap, strong, tiles
        if tiles and not tile_only:
            tile_only = (snap, strong, tiles)
            break                        # model-tile listing: descend from here rather than guess paths
    if tile_only:
        ctx.note(f"inventory: {tile_only[0].url} (model tiles only)")
        return tile_only
    raise _StepFailed("no new-inventory listing found")


def _cta_score(b: _Button) -> float:
    return _score({"text": b.text, "href": b.href or ""}, _CTA)


def _open_lead_form(ctx: _Ctx, follow_links: bool = True) -> tuple[_Snapshot, _Form] | None:
    """On the current VDP: a visible inline lead form, else click in-page CTA buttons until one
    appears, else follow a same-site CTA link for this vehicle (VIN in the URL, e.g. a
    "Get Today's Price" unlock page). Generic contact pages are never used."""
    snap, inline = _snapshot(ctx), None
    for _ in range(4):                   # inline forms and CTAs may hydrate late
        if form := _choose_form(snap):
            if _ctx_score(form) > 0:
                return snap, form
            inline = form                # untitled or off-topic: try the vehicle's buttons first
            break
        if any(_cta_score(b) >= 3 for b in snap.buttons):
            break
        ctx.page.mouse.wheel(0, 1500)
        ctx.page.wait_for_timeout(1500)
        snap = _snapshot(ctx)
    in_page, links, seen = [], [], set()
    for b in snap.buttons:
        s = _cta_score(b)
        key = (b.text.lower(), b.href)
        if s >= 2 and key not in seen:
            seen.add(key)
            if not b.href:
                in_page.append((s, b))
            elif s >= 4 and _same_site(b.href, ctx.home_host) and _VIN_RX.search(b.href):
                links.append((s, b))
    for _, b in sorted(in_page, key=lambda t: -t[0])[:4]:
        try:
            _loc(ctx, b.handle).click(timeout=4000)
        except Exception:
            try:
                _loc(ctx, b.handle).evaluate("e => e.click()")
            except Exception:
                continue
        for _ in range(5):
            ctx.page.wait_for_timeout(1000)
            snap = _snapshot(ctx)
            if inline:                   # the click must open a new form, not re-find the inline one
                snap = replace(snap, forms=tuple(f for f in snap.forms if f.handle != inline.handle))
            if form := _choose_form(snap):
                ctx.note(f'opened form via "{b.text}"')
                return snap, form
        ctx.page.keyboard.press("Escape")
    if inline and _ctx_score(inline) == 0:   # untitled inline form on the VDP beats leaving the page
        snap = _snapshot(ctx)
        if form := _choose_form(snap):
            return snap, form
    if follow_links:
        for _, b in sorted(links, key=lambda t: -t[0])[:2]:
            if _goto(ctx, b.href, settle_ms=4000) and (found := _open_lead_form(ctx, follow_links=False)):
                ctx.note(f'opened form via link "{b.text}" -> {ctx.page.url}')
                return found
    return None


def _find_vdp_with_form(ctx: _Ctx, strong: list[str], tiles: list[str]) -> tuple[str, _Form]:
    """Try up to 3 VDPs until one has a lead form; descend once through a model tile if needed."""
    if not strong and tiles:
        for tile in tiles[:2]:
            if _goto(ctx, tile):
                _, strong, _ = _wait_for_listing(ctx)
                if strong:
                    ctx.note(f"descended into {tile}")
                    break
    if not strong:
        raise _StepFailed("no vehicle detail links on the listing")
    for href in strong[:3]:
        if ctx.left() < 30:
            break
        if not _goto(ctx, href, settle_ms=4000):
            continue
        ctx.stage = Stage.VDP
        vdp = ctx.page.url
        ctx.note(f"vdp: {vdp}")
        if found := _open_lead_form(ctx):
            return vdp, found[1]
        ctx.note("no lead form on this VDP")
    raise _StepFailed("no lead form found on any tried VDP")


def _fill(ctx: _Ctx, form: _Form) -> None:
    by_handle = {f.handle: f for f in form.fields}
    for step in _plan_fill(form, ctx.contact):
        loc = _loc(ctx, step.handle)
        f = by_handle[step.handle]
        shown = {_Act.FILL: step.value, _Act.CHECK: "checked"}.get(step.act) or f.options[int(step.value)]
        try:
            if step.act is _Act.FILL:
                loc.fill(step.value, timeout=4000)
                got = loc.input_value(timeout=2000)
                if step.value.isdigit() and re.sub(r"\D", "", got) != step.value:
                    loc.fill("", timeout=2000)       # input mask swallowed .fill: type it key by key
                    loc.press_sequentially(step.value, delay=40)
                loc.dispatch_event("blur")
            elif step.act is _Act.SELECT:
                loc.select_option(index=int(step.value), timeout=4000)
            else:
                try:
                    loc.check(force=True, timeout=3000)
                except Exception:
                    loc.evaluate("e => { if (!e.checked) e.click(); }")
            ctx.filled.append((f.display or _role(f).value, shown))
        except Exception as e:
            ctx.note(f"could not {step.act.value} a field: {str(e).splitlines()[0][:80]}")


def _fields_visible(ctx: _Ctx, form: _Form) -> bool:
    for f in form.fields:
        if _role(f) in (_Role.EMAIL, _Role.PHONE):
            try:
                if _loc(ctx, f.handle).is_visible():
                    return True
            except Exception:
                pass
    return False


def _submit(ctx: _Ctx, form: _Form) -> tuple[Outcome, str]:
    email_variants = (ctx.contact.email, ctx.contact.email.replace("@", "%40"))

    def on_response(resp):
        try:
            req = resp.request
            body = req.post_data or ""
            if (req.method != "GET" and not _ANALYTICS_HOST.search(urlsplit(req.url).hostname or "")
                    and any(v in body or v in req.url for v in email_variants)):
                ctx.sent_our_data.append(resp.status)
        except Exception:
            pass

    ctx.page.on("response", on_response)
    before = _snapshot(ctx)
    if form.submit:
        try:
            _loc(ctx, form.submit).click(timeout=5000)
        except Exception:
            _loc(ctx, form.submit).evaluate("e => e.click()")
    else:
        _loc(ctx, form.handle).evaluate("f => f.requestSubmit ? f.requestSubmit() : f.submit()")
    ctx.stage = Stage.SUBMITTED
    nudged = False
    for tick in range(20):
        ctx.page.wait_for_timeout(1000)
        try:
            after = _snapshot(ctx)
        except Exception:
            continue                     # navigating to a thank-you page
        if verdict := _judge(before, after, ctx.contact, form_gone=not _fields_visible(ctx, form)):
            return verdict
        if reason := _blocked_reason(ctx, after):
            return Outcome.BLOCKED, reason
        if tick == 5 and not ctx.sent_our_data and after.url == before.url and form.is_form_tag and not nudged:
            nudged = True                # click provably sent nothing: one requestSubmit is safe
            ctx.note("submit click sent nothing; calling requestSubmit()")
            try:
                _loc(ctx, form.handle).evaluate("f => f.requestSubmit()")
            except Exception:
                pass
    if _captcha_widget(ctx) and not ctx.sent_our_data:
        return Outcome.BLOCKED, "form needs a CAPTCHA to be solved (not attempted by design)"
    if ok := [s for s in ctx.sent_our_data if s < 400]:
        return Outcome.SUBMITTED_UNCONFIRMED, f"request with our email returned HTTP {ok[-1]}, but no thank-you shown"
    if ctx.sent_our_data:
        return Outcome.REJECTED, f"request with our email returned HTTP {ctx.sent_our_data[-1]}"
    return Outcome.FAILED, "no confirmation, no error, and no request carrying our data was seen"


def run(url: str, contact: Contact = TEST_CONTACT, *, submit: bool = True, headless: bool = False,
        budget_s: float = 240) -> Report:
    """Drive one dealer site end to end. Never raises for site behaviour; bugs still raise."""
    from playwright.sync_api import sync_playwright

    if not re.match(r"https?://", url):
        url = "https://" + url
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if not host:
        raise ValueError(f"not a URL: {url}")
    shot = Path("runs") / f"{host}.png"
    outcome, inv_url, vdp_url, form_url = Outcome.FAILED, None, None, None
    with sync_playwright() as pw:
        # Prefer installed Chrome with a window: headless Chromium gets Akamai 403s on about half of
        # dealer sites. Fall back to bundled Chromium, then to headless when there is no display.
        browser, launched_as, launch_error = None, "", None
        for name, kw in (("chrome", {"channel": "chrome", "headless": headless}),
                         ("chromium", {"headless": headless}), ("headless chromium", {"headless": True})):
            try:
                browser, launched_as = pw.chromium.launch(**kw), name
                break
            except Exception as e:
                launch_error = e
        if browser is None:
            raise RuntimeError(f"could not start a browser: {launch_error}")
        page = browser.new_context(viewport={"width": 1366, "height": 900}).new_page()
        ctx = _Ctx(page, time.monotonic() + budget_s, host, contact)
        if launched_as != "chrome":
            ctx.note(f"browser: {launched_as} (Google Chrome with a window was not available)")
        try:
            home = _goto(ctx, url)
            if not home:
                raise _StepFailed("homepage did not load")
            ctx.home_host = (urlsplit(home.url).hostname or host).removeprefix("www.")  # follow redirects
            listing, strong, tiles = _find_inventory(ctx, home)
            ctx.stage, inv_url = Stage.INVENTORY, listing.url
            vdp_url, form = _find_vdp_with_form(ctx, strong, tiles)
            ctx.stage, form_url = Stage.FORM, page.url
            _fill(ctx, form)
            if not submit:
                outcome = Outcome.DRY_RUN
                ctx.note("dry run: form filled, not submitted")
            else:
                outcome, why = _submit(ctx, form)
                ctx.note(why)
        except _Blocked as e:
            outcome = Outcome.BLOCKED
            ctx.note(str(e))
        except _StepFailed as e:
            ctx.note(str(e))
        except Exception as e:           # Playwright timeouts etc. on odd sites: report, don't crash the batch
            ctx.note(f"error: {type(e).__name__}: {str(e).splitlines()[0][:150]}")
        try:
            shot.parent.mkdir(exist_ok=True)
            page.screenshot(path=str(shot))
        except Exception:
            shot = None
        browser.close()
    return Report(url, outcome, ctx.stage, inv_url, vdp_url, tuple(ctx.evidence), shot, form_url, tuple(ctx.filled))


_LOG_COLUMNS = ("Run at", "Dealer homepage", "Outcome", "Site response", "Inventory page", "Vehicle page (VDP)",
                "Form page", "Fields submitted", "Customer name", "Email", "Phone", "Zip", "Comment", "Screenshot",
                "Trace")


def log_report(r: Report, path: Path = Path("runs/submissions.xlsx"), contact: Contact = TEST_CONTACT,
               when: str | None = None) -> None:
    """Append one row per run to an Excel log (created with a header row on first use)."""
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font

    if path.exists():
        wb = load_workbook(path)
        ws = wb.active
    else:
        path.parent.mkdir(exist_ok=True)
        wb = Workbook()
        ws = wb.active
        ws.title = "Submissions"
        ws.append(_LOG_COLUMNS)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for col, width in zip("ABCDEFGHIJKLMNO", (19, 30, 22, 60, 45, 60, 45, 50, 12, 24, 13, 8, 34, 30, 80)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = "A2"
    ws.append((when or time.strftime("%Y-%m-%d %H:%M:%S"), r.url, r.outcome.value.upper(),
               r.evidence[-1] if r.evidence else "", r.inventory_url or "", r.vdp_url or "", r.form_url or "",
               "\n".join(f"{k}: {v}" for k, v in r.fields), contact.full_name, contact.email, contact.phone,
               contact.zip, contact.comment, str(r.screenshot or ""), "\n".join(r.evidence)))
    for cell in ws[ws.max_row]:
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Submit a 'Test Lead' new-vehicle inquiry on dealership websites.")
    ap.add_argument("urls", nargs="+", help="dealership homepage URL(s)")
    ap.add_argument("--dry-run", action="store_true", help="fill the form but do not click submit")
    ap.add_argument("--headless", action="store_true", help="headless browser (many dealer sites block it)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # site text may not fit the console codepage
    reports = []
    for u in args.urls:
        print(f"\n== {u}", flush=True)
        r = run(u, submit=not args.dry_run, headless=args.headless)
        reports.append(r)
        if r.form_url and r.form_url != r.vdp_url:
            print(f"  form was on: {r.form_url}")
        print(f"  => {r.outcome.value.upper()} (stage {r.stage.name})  screenshot: {r.screenshot}")
        if not args.dry_run:
            try:
                log_report(r)
            except PermissionError:      # workbook open in Excel
                print("  ! could not write runs/submissions.xlsx (is it open in Excel?)")
    print("\nSummary")
    for r in reports:
        print(f"  {r.outcome.value.upper():<10} {r.stage.name:<9} {r.url}  {r.vdp_url or ''}")
    goal = Outcome.DRY_RUN if args.dry_run else Outcome.CONFIRMED
    ok = sum(r.outcome is goal for r in reports)
    print(f"\n{ok}/{len(reports)} " + ("reached a filled form" if args.dry_run else "confirmed"))
    return 0 if ok == len(reports) else 1


if __name__ == "__main__":
    sys.exit(main())
