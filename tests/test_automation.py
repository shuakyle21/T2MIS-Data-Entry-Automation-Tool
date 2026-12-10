"""Stage 1 automation against fake T2MIS pages (headless bundled Chromium).

Pages are served with context.route; any other request is aborted and DNS
is disabled, so nothing reaches the real portal. All data is fictitious.
Setup: .venv/bin/python -m playwright install chromium
"""

import threading
import time
import unittest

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


def serve_fake_portal(context, requests):
    """Route the T2MIS URLs to fake pages; abort everything else."""

    def handle(route):
        req = route.request
        requests.append((req.method, req.url))
        if req.url.startswith(automation.REGISTER_URL):
            route.fulfill(content_type="text/html", body=REGISTER_HTML)
        elif req.url == automation.HOME_URL:
            route.fulfill(content_type="text/html", body=HOME_HTML)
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


if __name__ == "__main__":
    unittest.main()
