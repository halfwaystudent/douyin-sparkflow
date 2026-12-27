"""Cross-port manual login with a fully offline Playwright page and status feed."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright


class ManualLoginTests(unittest.TestCase):
    def test_return_and_save_gate(self):
        env = Environment(loader=FileSystemLoader("webui/templates"), autoescape=True)
        workspace = dict(state="active", active=True, ticket="ticket-" + "a" * 32)
        common = dict(asset_url=lambda name: "/static/" + name, request=SimpleNamespace(session={}),
                      csrf_token="fixture", manual_port=8789, console_port=8787,
                      ticket=workspace["ticket"], return_path="/login-workspace")
        pages = {
            "/manual-login": env.get_template("manual_login.html").render(**common),
            "/login-workspace": env.get_template("login_workspace.html").render(**common),
        }
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch()
            for mobile in (False, True):
                for mode in ("auto", "early", "logged_in", "logged_out", "queued"):
                    with self.subTest(mobile=mobile, mode=mode):
                        page = browser.new_page(viewport=dict(width=390 if mobile else 1280, height=840),
                                                is_mobile=mobile, has_touch=mobile)
                        page.set_default_timeout(5000)
                        requests = []
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))

                        def respond(route):
                            path = urlsplit(route.request.url).path
                            requests.append(path)
                            if path in pages:
                                return route.fulfill(content_type="text/html", body=pages[path])
                            if path.startswith("/static/") and Path("webui" + path).is_file():
                                return route.fulfill(path="webui" + path)
                            if path.endswith("/interaction/status"):
                                return route.fulfill(json=dict(ok=True, logged_in=False, review_ready=mode == "auto"))
                            if path == "/login-desktop/status":
                                return route.fulfill(json=dict(ok=True, workspace=workspace, running=True,
                                    logged_in=mode == "logged_in", review_ready=mode in {"auto", "early"},
                                    login_state=mode if mode.startswith("logged_") else "unknown"))
                            if path.endswith("/workspace-status"):
                                lease = dict(state="queued", active=False, position=2) if mode == "queued" else workspace
                                return route.fulfill(json=dict(ok=True, workspace=lease))
                            return route.fulfill(status=404, body="")

                        page.route("**/*", respond)
                        # The automatic return can navigate before DOMContentLoaded.
                        # For a manual return, wait for the deferred click handler.
                        page.goto("https://app.test:8789/manual-login",
                                  wait_until="commit" if mode == "auto" else "domcontentloaded")
                        if mode != "auto":
                            back = page.locator("[data-manual-back]")
                            back.tap() if mobile else back.click()
                        page.wait_for_url("https://app.test:8787/login-workspace*", wait_until="domcontentloaded")
                        self.assertNotIn(workspace["ticket"], page.url)
                        page.wait_for_function("""() => !document.getElementById('login-desktop-status-text')
                            .textContent.includes('正在检查登录工作区')""")
                        if mode != "queued":
                            page.wait_for_function("""() => document.getElementById('login-desktop-controls')
                                .dataset.workspaceActive === '1'""")
                            page.wait_for_function("""() => performance.getEntriesByType('resource')
                                .some(r => new URL(r.name).pathname === '/login-desktop/status')""")
                            self.assertIn("/login-desktop/status", requests)
                        save = page.locator(".login-desktop-save")
                        save.wait_for(state="visible" if mode in {"auto", "early", "logged_in"} else "hidden")
                        self.assertEqual(1, save.count())
                        self.assertNotIn("/login-desktop/save", requests)
                        self.assertNotIn("/login-desktop/release", requests)
                        self.assertEqual([], errors)
                        page.close()
            browser.close()
