"""Rendered record parameters survive the actual served JavaScript controllers."""
from pathlib import Path
import unittest
from tests import test_picker_experience_browser as picker_fixtures
from tests import test_workspace_lifecycle_browser as login_fixtures
STATIC=Path(__file__).resolve().parents[1]/'webui/static'

class RecordPickerEndpointTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.fixture=picker_fixtures.PickerExperienceBrowserTests();await self.fixture.asyncSetUp();self.addAsyncCleanup(self.fixture.asyncTearDown)
  self.page=self.fixture.page
  await self.page.evaluate("""() => {
   for(const picker of document.querySelectorAll('[data-refresh-url]'))picker.dataset.refreshUrl+='?ref=demo-record&generation=demo-generation';
  }""")
 async def test_served_friend_and_group_controllers_insert_suffix_before_query(self):
  await self.page.add_script_tag(path=str(STATIC/'account-pickers.js'))
  await self.page.wait_for_function('requests.length>=2')
  await self.page.wait_for_function("!document.querySelector('.friend-refresh-button').disabled && !document.querySelector('.group-refresh-button').disabled")
  await self.page.locator('.friend-refresh-button').click();await self.page.locator('.group-refresh-button').click()
  await self.page.wait_for_function('requests.filter(x=>x.post).length===2')
  urls=[r['url'] for r in await self.page.evaluate('requests')]
  for kind in ['friends','groups']:
   self.assertIn('/accounts/1/'+kind+'/refresh/status?ref=demo-record&generation=demo-generation',urls)
   self.assertIn('/accounts/1/'+kind+'/refresh/async?ref=demo-record&generation=demo-generation',urls)

class WorkspaceRecordPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_served_relogin_controller_submits_platform_id_ref_and_generation(self):
        fixture = login_fixtures.WorkspaceLifecycleBrowserTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        page = fixture.page
        await page.evaluate("""() => {
          for (const button of document.querySelectorAll('.login-desktop-open,.login-desktop-save')) {
            Object.assign(button.dataset, {
              reloginUniqueId:'111', reloginAccountRef:'a3', loginGeneration:'gen-a3',
            });
          }
          const prior = window.fetch;
          window.requests = [];
          window.fetch = (url, options={}) => {
            if (url === '/login-desktop/open' || url === '/login-desktop/save') {
              requests.push(Object.fromEntries(options.body.entries()));
            }
            return prior(url, options);
          };
        }""")
        await page.add_script_tag(path=str(STATIC / 'login-workspace.js'))
        await fixture.open(logged_in=True)
        await page.locator('.login-desktop-save').click()
        opened, saved = await page.evaluate('requests')
        self.assertEqual('relogin', opened['mode'])
        self.assertEqual(login_fixtures.TICKET, saved['ticket'])
        for fields in (opened, saved):
            self.assertEqual('111', fields['relogin_unique_id'])
            self.assertEqual('a3', fields['relogin_account_ref'])
            self.assertEqual('gen-a3', fields['login_generation'])
        self.assertEqual([], await fixture.calls('/accounts/cookies'))

if __name__=='__main__':unittest.main()
