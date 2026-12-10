"""Stage 1 and Stage 2 automation against fake T2MIS pages (headless Chromium).

Pages are served with context.route; any other request is aborted and DNS
is disabled, so nothing reaches the real portal. All data is fictitious.
Setup: .venv/bin/python -m playwright install chromium
"""

import re
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from app.services import automation
from app.workers.selenium_worker import SeleniumWorker

REGISTER_HTML = """<!doctype html><html><body>
<form id="regForm" method="post" action="/Registration/Register">
<input id="Family_name"><input id="First_name"><input id="Middle_name">
<input id="DateOfBirth" maxlength="10">
<select id="BRegionId"></select><select id="BProvinceId"></select><select id="BCityId"></select>
<select id="RegionId"></select><select id="ProvinceId"></select><select id="CityId"></select>
<select id="SexId"><option value="">--Select--</option><option value="1">Male</option><option value="2">Female</option></select>
<input id="Contact_no"><input id="Number_Street"><input id="Barangay">
<select id="District"></select>
<input type="radio" name="Allow" value="True"><input type="radio" name="Allow" value="False">
<input type="radio" name="Continue" value="Yes"><input type="radio" name="Continue" value="No">
<input type="submit" id="sendRegister" value="Next">
</form>
<h4>Fake Qualification NC II <a class="btn btn-blue pull-right btn-xs"
 href="/TVIAdmin/SearchStudent?tok=t1&amp;SchSchedId=744175">Enroll</a></h4>
<script>
window.__events = [];
document.addEventListener('click', e => __events.push('click:' + (e.target.id || e.target.name)), true);
document.getElementById('regForm').addEventListener('submit', e => { __events.push('submit'); e.preventDefault(); });
const tree = {
  "Region IV-A (CALABARZON)": {"Laguna": ["Calamba City", "Santa Rosa City", "Bay"],
                               "Cavite": ["Bacoor City", "Imus City"]},
  "NCR - National Capital Region": {"Metro Manila": ["City of Manila", "Quezon City", "Caloocan City"]},
  "Region VII (Central Visayas)": {"Cebu": ["Cebu City", "Mandaue City"]}
};
function fill(sel, items) {
  sel.innerHTML = '<option value="">--Select--</option>' +
    items.map((t, i) => '<option value="' + (i + 1) + '">' + t + '</option>').join('');
}
const $ = id => document.getElementById(id);
const label = s => s.selectedIndex > 0 ? s.options[s.selectedIndex].text : '';
function cascade(r, p, c) {
  fill(r, Object.keys(tree)); fill(p, []); fill(c, []);
  // Dependents load late, like the portal's AJAX cascades.
  r.addEventListener('change', () => { fill(p, []); fill(c, []);
    setTimeout(() => fill(p, Object.keys(tree[label(r)] || {})), 300); });
  p.addEventListener('change', () => { fill(c, []);
    setTimeout(() => fill(c, (tree[label(r)] || {})[label(p)] || []), 300); });
}
cascade($('BRegionId'), $('BProvinceId'), $('BCityId'));
cascade($('RegionId'), $('ProvinceId'), $('CityId'));
fill($('District'), []);
$('CityId').addEventListener('change', () =>
  setTimeout(() => fill($('District'), ['I', 'II', 'III', 'IV', 'Lone District']), 300));
</script></body></html>"""

HOME_HTML = "<!doctype html><html><body><p>Fake T2MIS home</p></body></html>"

# Stage 2 pages. Clicks and submits go to sessionStorage so they survive
# navigation; every request also lands in the route/server log.
CLICK_LOG_JS = """<script>
const __log = e => { const l = JSON.parse(sessionStorage.log || '[]'); l.push(e);
  sessionStorage.log = JSON.stringify(l); };
document.addEventListener('click', e => { const t = e.target.closest('a,button,input');
  __log('click:' + (t ? (t.id || t.getAttribute('name') || t.textContent.trim()) : e.target.tagName)); }, true);
document.addEventListener('submit', e => __log('submit:' + (e.target.id || e.target.action)), true);
</script>"""

# learner ID -> (name, schedule the result link targets, ULIId);
# None targets the searched schedule, "" leaves SchSchedId off the link.
LEARNERS = {
    "FAKE-1001": ("Dela Prueba, Juana", None, "18430001"),
    "FAKE-2002": ("Santos, Pedro Ficticio", "111111", "18430002"),
    "FAKE-3003": ("Reyes, Ana Ficticia", "", "18430003"),
}


def search_html(sched, results=""):
    sched_input = (
        "" if sched is None
        else f'<input type="text" name="SchSchedId" value="{sched}" hidden="hidden">'
    )
    return f"""<!doctype html><html><body>
<form action="/TVIAdmin/SearchStudentproc" id="searchForm" method="get">
<input type="text" name="uliFilter">{sched_input}
<button type="submit" class="btn btn-blue">Search</button></form>
{results}{CLICK_LOG_JS}</body></html>"""


def results_html(learner, sched):
    if learner not in LEARNERS:
        return "<p>No record found.</p>"
    name, link_sched, uli = LEARNERS[learner]
    sched_param = "" if link_sched == "" else (
        f"&amp;SchSchedId={link_sched or sched or automation.DEFAULT_SCHED_ID}")
    return f"""<table><tr><td><code>{learner}</code></td><td><strong>{name}</strong></td>
<td><a href="/TVIAdmin/ScheduleEnrollsAdd?tok=z{sched_param}&amp;ULIId={uli}"
 class="btn btn-warning btn-xs">Enroll</a></td></tr></table>"""


def details_html(sched, uli, panel=True):
    uli_input = "" if uli is None else f'<input type="hidden" name="ULIId" value="{uli}">'
    opts = lambda *xs: '<option value="">--Select--</option>' + "".join(
        f'<option value="{i + 1}">{x}</option>' for i, x in enumerate(xs))
    box = lambda v, label: (
        f'<label><input type="checkbox" name="selectedTypes" value="{v}"> {label}</label>')
    show = "setTimeout(() => $('pwdPanel').style.display = '', 300)" if panel else ""
    return f"""<!doctype html><html><body>
<form action="/TVIAdmin/ScheduleEnrollsAdd?tok=z&amp;SchSchedId={sched}&amp;ULIId={uli}" method="post">
<input type="hidden" name="SchSchedId" value="{sched}">{uli_input}
<select id="CivilId">{opts("Single", "Married", "Widow/er", "Separated")}</select>
<select id="EducIdId">{opts("Elementary Graduate", "High School Graduate",
                            "Senior High School Graduate", "College Graduate")}</select>
<select id="PWDClientID">{opts("Yes", "No")}</select>
<div id="pwdPanel" style="display:none"><select id="PwdId">{opts(
    "Visual Disability", "Hearing Disability", "Mental/Intellectual")}</select>
<select id="CauseId">{opts("Congenital", "Acquired")}</select></div>
<select id="EmpTypeId">{opts("Employed", "Unemployed", "Self-Employed")}</select>
{box(1, "Student")}{box(2, "4Ps Beneficiary")}{box(3, "Others")}
<input type="checkbox" name="selectedTypes" value="OFW">
<input type="radio" name="Continue" value="Yes"
 onclick="document.getElementById('confirm').disabled = false">
<input type="radio" name="Continue" value="No">
<input type="submit" id="confirm" value="Create" disabled></form>
<script>const $ = id => document.getElementById(id);
$('PWDClientID').addEventListener('change', e => {{
  if (e.target.options[e.target.selectedIndex].text === 'Yes') {{ {show} }} }});</script>
{CLICK_LOG_JS}</body></html>"""


def stage2_page(path, query):
    """Fake Stage 2 page for a TVIAdmin path, or None. Shared with the harness."""
    q = {k: v[0] for k, v in query.items()}
    sched = q.get("SchSchedId")
    if path.endswith("/SearchStudent"):
        return search_html(None if q.get("noSched") else sched)
    if path.endswith("/SearchStudentproc"):
        return search_html(sched, results_html(q.get("uliFilter", ""), sched))
    if path.endswith("/ScheduleEnrollsAdd"):
        uli = None if q.get("noUli") else q.get("ULIId")
        return details_html(sched, uli, panel=not q.get("noPanel"))
    return None

ROW = {
    "last_name": "Dela Prueba",
    "first_name": "Juana",
    "middle_name": "Ficticia",
    "dob": "01/02/1990",
    "b_region": "calabarzon",
    "b_province": "laguna",
    "b_city": "santa rosa",
    "region": "NCR",
    "province": "Metro Manila",
    "city": "Quezon",
    "sex": "Female",
    "mobile": "09000000000",
    "street": "Purok 1",
    "barangay": "Barangay Uno",
    "district": "3rd",
    "allow": "True",
    "continue": "Yes",
}


PORTAL = "https://t2mis.tesda.gov.ph"  # never reached: routed, DNS disabled
SEARCH_PATH = "/TVIAdmin/SearchStudent?tok=t1&SchSchedId="
DETAILS_PATH = "/TVIAdmin/ScheduleEnrollsAdd?tok=z&SchSchedId="
DETAILS = {
    "civil": "single",
    "educ": "college",
    "client_type": "Student, others, ofw, Nonexistent Type",
    "disability": "visual",
    "emp_type": "unemployed",
}


def serve_fake_portal(context, requests):
    """Route the T2MIS URLs to fake pages; abort everything else."""

    def handle(route):
        req = route.request
        requests.append((req.method, req.url))
        if req.url.startswith(automation.REGISTER_URL):
            route.fulfill(content_type="text/html", body=REGISTER_HTML)
        elif req.url == automation.HOME_URL:
            route.fulfill(content_type="text/html", body=HOME_HTML)
        elif (body := stage2_page(urlsplit(req.url).path,
                                  parse_qs(urlsplit(req.url).query))) is not None:
            route.fulfill(content_type="text/html", body=body)
        else:
            route.abort()

    context.route("**/*", handle)


class AutomationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.context.set_default_timeout(5000)
        self.context.on("dialog", lambda d: None)
        self.requests = []
        serve_fake_portal(self.context, self.requests)
        self.page = self.context.new_page()

    def tearDown(self):
        self.context.close()

    def value(self, field_id):
        return self.page.locator(f"#{field_id}").input_value()

    def selected(self, field_id):
        return self.page.locator(f"#{field_id}").evaluate(
            "s => s.options[s.selectedIndex].text"
        )

    def test_fill_registration_fuzzy_cascades_and_fill_only(self):
        result = automation.fill_registration(self.page, dict(ROW))
        self.assertEqual(
            result,
            {
                "birth": ("Region IV-A (CALABARZON)", "Laguna", "Santa Rosa City"),
                "present": ("NCR - National Capital Region", "Metro Manila", "Quezon City"),
                "sex": "Female",
                "district": "III",
                "dob_mismatch": None,
            },
        )
        self.assertEqual(self.value("Family_name"), "Dela Prueba")
        self.assertEqual(self.value("DateOfBirth"), "01/02/1990")
        self.assertEqual(self.value("Contact_no"), "09000000000")
        self.assertEqual(self.selected("BCityId"), "Santa Rosa City")
        self.assertEqual(self.selected("CityId"), "Quezon City")
        self.assertTrue(self.page.locator("//input[@name='Allow'][@value='True']").is_checked())
        self.assertTrue(self.page.locator("//input[@name='Continue'][@value='Yes']").is_checked())
        # Fill-only: Next/sendRegister never clicked, form never submitted.
        events = self.page.evaluate("window.__events")
        self.assertNotIn("click:sendRegister", events)
        self.assertNotIn("submit", events)
        self.assertEqual([m for m, _ in self.requests if m != "GET"], [])

    def test_dob_mismatch_reported(self):
        row = dict(ROW, dob="1990-01-02T00")  # maxlength=10 truncates it
        result = automation.fill_registration(self.page, row)
        self.assertEqual(
            result["dob_mismatch"],
            "DOB mismatch: entered '1990-01-02T00', field shows '1990-01-02'",
        )

    def test_no_match_raises(self):
        automation.goto_register_form(self.page)
        with self.assertRaisesRegex(ValueError, "No match for SexId='zzzz'"):
            automation.select_by_fuzzy_text(self.page, "SexId", "zzzz")

    def test_select_raises_when_options_change_during_select(self):
        self.page.set_content(
            """<select id="S"><option>--</option><option>Alpha</option></select>
            <script>document.getElementById('S').addEventListener('change', e => {
              e.target.innerHTML = '<option>Other</option><option>Alpha</option>';
            });</script>"""
        )
        with self.assertRaisesRegex(ValueError, "options changed"):
            automation.select_by_fuzzy_text(self.page, "S", "alpha")

    def test_radio_click_falls_back_when_covered(self):
        self.page.set_content(
            """<input type="radio" name="Allow" value="True">
            <div style="position:fixed;inset:0;background:#fff"></div>"""
        )
        automation.select_radio_by_name_value(self.page, "Allow", "True")
        self.assertTrue(self.page.locator("input").is_checked())

    def test_radio_click_waits_until_enabled(self):
        self.page.set_content(
            """<input type="radio" name="Allow" value="True" disabled>
            <script>window.__clicks = [];
            document.addEventListener('click', e => __clicks.push(e.target.disabled), true);
            setTimeout(() => document.querySelector('input').disabled = false, 3500);</script>"""
        )
        automation.select_radio_by_name_value(self.page, "Allow", "True")
        self.assertEqual(self.page.evaluate("window.__clicks"), [False])

    def test_radio_never_clickable_raises_without_checking(self):
        for attrs in ("disabled", 'style="display:none"'):
            with self.subTest(attrs=attrs):
                self.page.set_content(f'<input type="radio" name="Allow" value="True" {attrs}>')
                with self.assertRaises(PlaywrightTimeoutError):
                    automation.select_radio_by_name_value(self.page, "Allow", "True")
                self.assertFalse(self.page.locator("input").is_checked())

    def test_worker_pump_tracks_navigation_and_returns_on_stop(self):
        self.page.goto(automation.HOME_URL)
        worker = SeleniumWorker([])
        worker._page = self.page
        # Navigation the worker did not start, like the operator clicking.
        self.page.evaluate(
            f"setTimeout(() => location.href = {automation.REGISTER_URL!r}, 100)"
        )
        threading.Timer(1.0, worker.request_stop).start()
        start = time.monotonic()
        self.assertIsNone(worker._await_decision())
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(self.page.url, automation.REGISTER_URL)

    # ---- Stage 2 ----
    def open(self, path):
        self.page.goto(PORTAL + path)
        del self.requests[:]

    def paths(self):
        return [(m, urlsplit(u).path) for m, u in self.requests]

    def click_log(self):
        return self.page.evaluate("JSON.parse(sessionStorage.log || '[]')")

    def assert_never_enrolled(self):
        """Learner-row Enroll, Create (#confirm) and Submit never clicked."""
        self.assertNotIn(("GET", "/TVIAdmin/ScheduleEnrollsAdd"), self.paths())
        self.assertEqual([m for m, _ in self.requests if m != "GET"], [])
        self.assertNotIn("click:confirm", self.click_log())
        self.assertNotIn("click:Enroll", self.click_log())

    def test_search_via_menu_reports_match_without_enrolling(self):
        self.page.goto(automation.HOME_URL)
        result = automation.search_learner_for_enroll(self.page, "FAKE-1001", "744175")
        self.assertEqual(
            result,
            {
                "phase": "search",
                "learner_id": "FAKE-1001",
                "match_text": "FAKE-1001 Dela Prueba, Juana Enroll",
                "enroll_ready": True,
                "uli_id": "18430001",
                "page_url": PORTAL + "/TVIAdmin/SearchStudentproc?uliFilter=FAKE-1001&SchSchedId=744175",
            },
        )
        self.assertEqual(self.click_log(), ["click:Search", "submit:searchForm"])
        self.assert_never_enrolled()

    def test_search_no_match(self):
        self.open(SEARCH_PATH + "744175")
        result = automation.search_learner_for_enroll(
            self.page, "FAKE-9999", "744175", navigate=False
        )
        self.assertFalse(result["enroll_ready"])
        self.assertIsNone(result["uli_id"])
        self.assertIn("No record found", result["match_text"])

    def test_search_aborts_on_form_schedule_mismatch(self):
        self.open(SEARCH_PATH + "999999")
        with self.assertRaisesRegex(ValueError, "Schedule mismatch.*'999999'.*'744175'"):
            automation.search_learner_for_enroll(
                self.page, "FAKE-1001", "744175", navigate=False
            )
        self.assertEqual(self.requests, [])  # Search never clicked

    def test_search_aborts_when_result_link_targets_other_schedule(self):
        self.open(SEARCH_PATH + "744175")
        with self.assertRaisesRegex(ValueError, "different schedule.*SchSchedId=111111"):
            automation.search_learner_for_enroll(
                self.page, "FAKE-2002", "744175", navigate=False
            )
        self.assert_never_enrolled()

    def test_result_link_schedule_must_equal_not_contain(self):
        # noSched skips the form check so only the result-link check runs.
        for learner, sched in (("FAKE-1001", "74417"), ("FAKE-3003", "744175")):
            with self.subTest(learner=learner, sched=sched):
                self.open(SEARCH_PATH + "744175&noSched=1")
                with self.assertRaisesRegex(ValueError, "different schedule"):
                    automation.search_learner_for_enroll(
                        self.page, learner, sched, navigate=False
                    )
                self.assert_never_enrolled()

    def test_slow_search_response_submits_once(self):
        self.open(SEARCH_PATH + "744175")
        # Response slower than _click's 3 s probe; sleeping here holds it back.
        self.page.route("**/SearchStudentproc*", lambda r: (time.sleep(4), r.fallback()))
        result = automation.search_learner_for_enroll(
            self.page, "FAKE-1001", "744175", navigate=False
        )
        self.assertTrue(result["enroll_ready"])
        self.assertEqual(self.paths(), [("GET", "/TVIAdmin/SearchStudentproc")])
        self.assert_never_enrolled()

    def test_absent_schedule_field_skips_only_that_check(self):
        self.open(SEARCH_PATH + "744175&noSched=1")
        self.assertIsNone(automation.read_form_schedule(self.page))
        result = automation.search_learner_for_enroll(
            self.page, "FAKE-1001", "744175", navigate=False
        )
        self.assertTrue(result["enroll_ready"])

    def test_schedule_read_error_fails_closed(self):
        boom = mock.patch.object(Locator, "input_value", side_effect=PlaywrightError("boom"))
        self.open(SEARCH_PATH + "744175")
        with boom, self.assertRaisesRegex(PlaywrightError, "boom"):
            automation.search_learner_for_enroll(
                self.page, "FAKE-1001", "744175", navigate=False
            )
        self.assertEqual(self.requests, [])  # Search never clicked
        self.open(DETAILS_PATH + "744175&ULIId=18430001")
        with boom, self.assertRaisesRegex(PlaywrightError, "boom"):
            automation.fill_enroll_details(self.page, DETAILS, "744175", "18430001")
        self.assertEqual(self.selected("CivilId"), "--Select--")
        self.assertEqual(self.click_log(), [])

    def test_fill_enroll_details_partial_client_type_fill_only(self):
        self.open(DETAILS_PATH + "744175&ULIId=18430001")
        result = automation.fill_enroll_details(self.page, DETAILS, "744175", "18430001")
        self.assertEqual(
            result["set"],
            {
                "civil": "Single",
                "education": "College Graduate",
                "client_type": ["Student", "Others", "OFW"],
                "pwd": "Yes",
                "disability": "Visual Disability",
                "employment": "Unemployed",
                "continue": "Yes",
            },
        )
        self.assertIn(
            "Client Type unmatched: ['Nonexistent Type'] (check manually)", result["manual"]
        )
        self.assertEqual((result["sched"], result["uli_id"]), ("744175", "18430001"))
        checked = self.page.locator("[name=selectedTypes]:checked").evaluate_all(
            "bs => bs.map(b => b.value)"
        )
        self.assertEqual(checked, ["1", "3", "OFW"])
        self.assertEqual(self.selected("PwdId"), "Visual Disability")
        # Continue=Yes enables Create for the operator; Create is never clicked.
        self.assertTrue(self.page.locator("#confirm").is_enabled())
        self.assert_never_enrolled()

    def test_details_mismatch_aborts_before_filling(self):
        cases = [
            ("744175&ULIId=18430001", "18439999", "ULIId='18430001', expected '18439999'"),
            ("111111&ULIId=18430001", "18430001", "schedule '111111', expected '744175'"),
            # ULIId field absent: the schedule check still runs.
            ("111111&ULIId=18430001&noUli=1", "18430001", "schedule '111111'"),
        ]
        for query, uli, message in cases:
            with self.subTest(query=query):
                self.open(DETAILS_PATH + query)
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    automation.fill_enroll_details(self.page, DETAILS, "744175", uli)
                self.assertEqual(self.selected("CivilId"), "--Select--")
                self.assertFalse(self.page.locator("#confirm").is_enabled())

    def test_worker_row_schedule_override_mismatch_never_searches(self):
        self.open(SEARCH_PATH + "744175")
        worker = SeleniumWorker([], mode="enroll")
        worker._page = self.page
        worker._actual_sched = "744175"
        failed = []
        worker.row_failed.connect(lambda idx, msg: failed.append((idx, msg)))
        threading.Timer(0.5, worker.request_stop).start()
        row = {"Learner's ID": "FAKE-1001", "SchSchedId": "111111"}
        self.assertIsNone(worker._run_enroll_row(self.page, 0, row))
        self.assertEqual(
            failed, [(0, "Row targets schedule 111111 but the open schedule is 744175.")]
        )
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
