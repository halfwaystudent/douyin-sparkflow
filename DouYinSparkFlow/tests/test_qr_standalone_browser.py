"""The current login page keeps QR access inside the authorized workspace."""
import unittest
from tests import test_workspace_lifecycle_browser as fixtures


class StandaloneQrBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.WorkspaceLifecycleBrowserTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.page = self.fixture.page
        await self.fixture.app()
        self.image = self.page.locator("[data-login-qr]")

    async def test_qr_is_hidden_until_workspace_is_owned(self):
        self.assertTrue(await self.image.is_hidden())
        await self.fixture.open()
        await self.page.clock.run_for(501)
        await self.page.wait_for_function("!document.querySelector('[data-login-qr]').hidden")
        self.assertTrue((await self.image.get_attribute("src") or "").startswith("blob:"))
        self.assertEqual(1, len(await self.fixture.calls("/login-desktop/qr")))

    async def test_closing_workspace_removes_the_local_image(self):
        await self.fixture.open()
        await self.page.clock.run_for(501)
        await self.page.wait_for_function("!document.querySelector('[data-login-qr]').hidden")
        await self.page.locator(".login-desktop-close").click()
        self.assertTrue(await self.image.is_hidden())
        self.assertIsNone(await self.image.get_attribute("src"))


if __name__ == "__main__":
    unittest.main()
