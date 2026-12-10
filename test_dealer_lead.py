"""Offline tests for the decision logic, using URLs, fields and page text taken from real dealer sites.
No browser or network needed.  Run:  python -m unittest -v   (or: python test_dealer_lead.py)"""
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from dealer_lead import (TEST_CONTACT, _ANALYTICS_HOST, _VDP_STRONG, _VDP_TILE, _VIN_RX, Outcome, Report, Stage,
                         _Act, _Field, _Form, _Link, _Role, _Snapshot, _choose_form, _ctx_score, _judge,
                         _plan_fill, _rank_inventory_links, _role, _vdp_score, log_report)

_n = 0


def field(attrs, type_="text", tag="input", visible=True, required=False, options=()):
    global _n
    _n += 1
    return _Field((0, f"d{_n}"), tag, type_, attrs.lower(), required, visible, "", options)


def snap(lines=(), url="https://d.com/vdp", forms=(), links=()):
    return _Snapshot(url, "", frozenset(lines), tuple(links), (), tuple(forms))


class LinkScoring(unittest.TestCase):
    VDPS = [
        "https://www.bmwofsterling.com/new-Sterling-2027-BMW-M4-Competition+xDrive-WBS33HK03VCZ47452",
        "https://www.planethonda.com/viewdetails/new/19xfl2h88ve002696/2027-honda-civic-4dr-car",
        "https://www.chapmanfordaz.com/detail/new/2027/Ford/Maverick/270393/CAU",
        "https://www.toyotaofdallas.com/new/Toyota/2027-Toyota-Corolla-482639b9ac184e8ee10f99eb1b4f1f1c.htm",
        "https://www.pagetoyota.com/viewdetails/new/4t36crav1vu50a806/2027-toyota-rav4-sport-utility?type=lease",
        "https://www.example.com/inventory/new-2026-honda-accord-ex-1HGCY1F23TA097392/",
    ]
    NOT_VDPS = [
        "https://www.toyotaofdallas.com/toyota-reviews/2026-bz.htm",
        "https://www.longotoyota.com/2026-rav4.html",
        "https://www.longotoyota.com/vehicle-protection-plans.html",
        "https://www.planethonda.com/specials/vehicle-specials",
        "https://www.toyotaofdallas.com/used-inventory/index.htm",
    ]

    def test_vehicle_pages_score_as_vdp(self):
        for u in self.VDPS:
            self.assertGreaterEqual(_vdp_score(u), _VDP_STRONG, u)

    def test_research_specials_and_used_pages_do_not(self):
        for u in self.NOT_VDPS:
            self.assertLess(_vdp_score(u), _VDP_TILE, u)

    def test_model_tile_is_a_listing_not_a_vdp(self):
        tile = "https://www.pagetoyota.com/inventory/new/toyota/rav4?years=2027&paymenttype=cash"
        self.assertTrue(_VDP_TILE <= _vdp_score(tile) < _VDP_STRONG)

    def test_vin_must_stand_alone(self):
        self.assertTrue(_VIN_RX.search("https://express.toyotaofdallas.com/express/5YFB4MDE6VP544218?deal_type=cash"))
        self.assertFalse(_VIN_RX.search("https://www.mbofwalnutcreek.com/contact.htm"))
        self.assertFalse(_VIN_RX.search(self.VDPS[3]))     # Dealer.com 32-char hex id

    def test_inventory_link_beats_decoys(self):
        home = snap(url="https://www.longotoyota.com/", links=(
            _Link("https://www.longotoyota.com/reserve-now", "Reserve Your New Toyota"),
            _Link("https://www.longotoyota.com/like-new-toyota.html", "Like New Toyota"),
            _Link("https://www.longotoyota.com/new-toyota-specials-los-angeles.html", "New Toyota Specials"),
            _Link("https://www.longotoyota.com/2026-toyota-c-hr.html", "ALL-NEW 2026 TOYOTA C-HR"),
            _Link("https://smartpath.othersite.com/inventory?type=new", "SMARTPATH"),
            _Link("https://www.longotoyota.com/searchnew.aspx", "New Toyota Inventory"),
        ))
        self.assertEqual(_rank_inventory_links(home, "longotoyota.com"), ["https://www.longotoyota.com/searchnew.aspx"])


class Forms(unittest.TestCase):
    def setUp(self):
        # Team Velocity modal (planethonda): its honeypot input is visible-sized and only caught by name.
        self.tv = [field("honeypotvalue honeypot"), field("firstname first name*"), field("lastname last name*"),
                   field("emailaddress email address*", "email"), field("phonenumber phone number"),
                   field("zipcode zip code*"), field("textarea comments", "", "textarea")]
        self.lead = _Form((0, "f1"), tuple(self.tv), "confirm availability", (0, "s1"), True)

    def test_field_roles(self):
        self.assertEqual([_role(f) for f in self.tv], [_Role.HONEYPOT, _Role.FIRST, _Role.LAST, _Role.EMAIL,
                                                       _Role.PHONE, _Role.ZIP, _Role.COMMENT])
        self.assertIs(_role(field("v-0-0 name (required)")), _Role.FULL_NAME)
        self.assertIs(_role(field("website", visible=False)), _Role.HONEYPOT)

    def test_checkboxes(self):
        self.assertIs(_role(field("i'm a first-time buyer", "checkbox")), _Role.OTHER)
        self.assertIs(_role(field("tcpa_consent by checking this box, you agree", "checkbox")), _Role.CONSENT)
        self.assertIs(_role(field("smsconsent no, i do not want to receive sms notifications", "checkbox")),
                      _Role.OTHER)

    def test_lead_form_beats_decoys(self):
        friend = _Form((0, "f2"), (field("friendsname friend's name"), field("friendsemail friend's email", "email"),
                                   field("firstname your name"), field("email your email", "email")),
                       "email a friend", (0, "s2"), True)
        search = _Form((0, "f3"), (field("q search by make, model"),), "search", None, True)
        self.assertIs(_choose_form(snap(forms=(friend, search, self.lead))), self.lead)

    def test_shipping_quote_form_is_not_an_inquiry(self):
        # Larry H. Miller (Dealer.com): the heading sits outside the <form>, whose own text says "get quote".
        ship = _Form((0, "f5"), (), " quote-form  Get it Shipped! first name last name email phone zip code get quote",
                     (0, "s5"), True)
        self.assertLess(_ctx_score(ship), 0)
        self.assertGreater(_ctx_score(self.lead), 0)

    def test_fill_plan_skips_honeypot_and_splits_name(self):
        filled = {s.handle: s.value for s in _plan_fill(self.lead, TEST_CONTACT) if s.act is _Act.FILL}
        self.assertNotIn(self.tv[0].handle, filled)
        self.assertEqual((filled[self.tv[1].handle], filled[self.tv[2].handle]), ("Test", "Lead"))

    def test_preferred_contact_picks_email(self):
        pref = field("preferredcontact preferred contact", "", "select",
                     options=("-- Select --", "Phone", "Email", "Text"))
        step = _plan_fill(_Form((0, "f4"), (pref,), "", None, True), TEST_CONTACT)[0]
        self.assertEqual((step.act, step.value), (_Act.SELECT, "2"))


class Judging(unittest.TestCase):
    before = snap({"Thank you for visiting Planet Honda"})

    def judge(self, line, **kw):
        return _judge(self.before, snap(self.before.text_lines | {line}), **kw)

    def test_standing_text_is_ignored(self):
        self.assertIsNone(_judge(self.before, self.before))

    def test_specific_confirmation(self):
        self.assertIs(self.judge("Thank you! Your request has been received.")[0], Outcome.CONFIRMED)
        self.assertIs(self.judge("Thank you for your request! A member of our team will be in contact")[0],
                      Outcome.CONFIRMED)

    def test_bare_thank_you_needs_the_form_gone(self):
        self.assertIsNone(self.judge("Thank You!"))
        self.assertIs(self.judge("Thank You!", form_gone=True)[0], Outcome.CONFIRMED)   # DealerOn

    def test_confirm_url(self):
        moved = snap(url="https://d.com/contact-form-confirm.htm?formId=x")
        self.assertIs(_judge(self.before, moved)[0], Outcome.CONFIRMED)

    def test_echoed_name(self):
        self.assertIs(self.judge("TEST LEAD'S DEAL")[0], Outcome.CONFIRMED)    # Galpin / AutoFi

    def test_validation_error_and_captcha(self):
        self.assertIs(self.judge("Please enter a valid phone number")[0], Outcome.REJECTED)
        self.assertIs(self.judge("Please complete the security challenge.")[0], Outcome.BLOCKED)

    def test_unrelated_new_text_is_not_an_error(self):
        self.assertIsNone(self.judge("Error 404 widget"))
        self.assertIsNone(self.judge("Price must be confirmed with dealer"))

    def test_analytics_beacons_are_not_lead_requests(self):
        self.assertTrue(_ANALYTICS_HOST.search("www.google-analytics.com"))
        self.assertFalse(_ANALYTICS_HOST.search("www.koonsford.com"))


class ExcelLog(unittest.TestCase):
    def test_rows_append_under_one_header(self):
        r = Report("https://d.com", Outcome.CONFIRMED, Stage.SUBMITTED, "https://d.com/new", "https://d.com/vdp",
                   ("vdp: x", 'site said: "Thank You!"'), None, "https://d.com/vdp", (("First Name", "Test"),))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "log.xlsx"
            log_report(r, path)
            log_report(r, path)
            rows = list(load_workbook(path).active.values)
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows[1][2], rows[1][7]), ("CONFIRMED", "First Name: Test"))


if __name__ == "__main__":
    unittest.main()
