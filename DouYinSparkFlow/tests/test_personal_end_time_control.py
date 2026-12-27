"""The simplified account schedule uses three native fields and forbids cross-day windows."""
import json
import re
import unittest
from unittest.mock import patch
from playwright.async_api import async_playwright
from core import personal_streak
from tests import test_shared_security as fixtures


@patch.dict("os.environ", {"SPARKFLOW_UNIFIED_SCHEDULE": "1"})
class PersonalEndTimeControlTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SharedConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.login()
        self.csrf = self.fixture.token(self.client)

    def test_simplified_time_controls_render_without_clutter(self):
        page = self.client.get('/preferences/streak')
        self.assertIn('type="time" name="end_time"', page.text)
        self.assertIn('name="time"', page.text)
        self.assertIn('name="timezone"', page.text)
        self.assertIn('name="schedule_mode" value="custom"', page.text)
        self.assertNotIn('name="end_midnight"', page.text)
        self.assertNotIn('<select name="schedule_mode"', page.text)
        for marker in ('personal-enabled-help', 'personal-end-help', 'personal-timezone-help', 'personal-schedule-mode-help', '全天时段为'):
            self.assertNotIn(marker, page.text)
        self.assertLess(page.text.count('<option'), 50)

    def test_same_day_time_saves_cleanly(self):
        html = self.client.get('/preferences/streak').text
        rev = re.search(r'name="edit_revision" value="([^"]*)"', html).group(1)
        ref = re.search(r'name="account_ref" value="([^"]*)"', html).group(1)
        form = {'csrf_token': self.csrf, 'edit_revision': rev, 'account_ref': ref, 'enabled': 'on', 'time': '18:00',
                'end_time': '20:17', 'timezone': 'Asia/Shanghai', 'schedule_mode': 'custom',
                'template_mode': 'custom', 'messages': 'only-personal'}
        response = self.client.post('/preferences/streak', data=form, follow_redirects=False)
        self.assertEqual(303, response.status_code, response.text[:500])
        saved = personal_streak.preferences({'username': 'alice', 'role': 'user'}, ref)
        self.assertEqual('20:17', saved['end_time'])
        self.assertEqual('18:00', saved['time'])
        self.assertEqual('custom', saved['schedule_mode'])
        page = self.client.get('/preferences/streak?account_ref=' + ref)
        self.assertIn('name="end_time" value="20:17"', page.text)

    def test_cross_day_or_midnight_overflow_rejected_by_backend(self):
        html = self.client.get('/preferences/streak').text
        rev = re.search(r'name="edit_revision" value="([^"]*)"', html).group(1)
        ref = re.search(r'name="account_ref" value="([^"]*)"', html).group(1)
        before_end = personal_streak.preferences({'username': 'alice', 'role': 'user'}, ref)['end_time']
        for start, end in [('18:00', '02:00'), ('23:59', '00:00'), ('12:00', '12:00'), ('09:00', '00:30')]:
            form = {'csrf_token': self.csrf, 'edit_revision': rev, 'account_ref': ref, 'enabled': 'on', 'time': start,
                    'end_time': end, 'timezone': 'Asia/Shanghai', 'schedule_mode': 'custom',
                    'template_mode': 'custom', 'messages': 'only-personal'}
            response = self.client.post('/preferences/streak', data=form, follow_redirects=False)
            self.assertEqual(400, response.status_code, (start, end, response.status_code))
            self.assertIn('结束时间', response.text)
        self.assertEqual(before_end, personal_streak.preferences({'username': 'alice', 'role': 'user'}, ref)['end_time'])


class PersonalEndTimeBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_script_enforces_same_day_window_without_extra_fields(self):
        fixture = fixtures.SharedConsoleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client = fixture.login()
        html = client.get('/preferences/streak').text
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        async with async_playwright() as runtime:
            browser = await runtime.chromium.launch()
            try:
                page = await browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                await page.route('**/*', lambda route: route.abort())
                await page.set_content('<form id="f"><input type="time" name="time" value="10:00" required><input type="time" name="end_time" value="12:00" required></form>')
                await page.add_script_tag(content=script)
                start = page.locator('[name="time"]')
                end = page.locator('[name="end_time"]')
                self.assertEqual('10:01', await end.get_attribute('min'))
                self.assertEqual('23:59', await end.get_attribute('max'))
                await start.fill('18:00')
                self.assertEqual('18:01', await end.get_attribute('min'))

                await end.fill('17:30')
                blocked = await page.evaluate("() => { const ev = new Event('submit', {bubbles: true, cancelable: true}); document.getElementById('f').dispatchEvent(ev); return ev.defaultPrevented; }")
                self.assertTrue(blocked)
                self.assertNotEqual('', await end.evaluate('e => e.validationMessage'))

                await end.fill('20:17')
                allowed = await page.evaluate("() => { const ev = new Event('submit', {bubbles: true, cancelable: true}); document.getElementById('f').dispatchEvent(ev); return !ev.defaultPrevented; }")
                self.assertTrue(allowed)
                values = await page.locator('form').evaluate('f => Object.fromEntries(new FormData(f))')
                self.assertEqual('20:17', values['end_time'])
                self.assertNotIn('end_midnight', values)
            finally:
                await browser.close()
