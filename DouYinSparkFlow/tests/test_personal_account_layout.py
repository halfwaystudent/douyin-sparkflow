"""Account-scoped template, editor, and navigation checks using offline fixtures."""

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import expect, sync_playwright

from webui.text_clean import clean_display_name

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "webui" / "static"
ORIGIN = "http://sparkflow.test"
TEMPLATES = Environment(
    loader=FileSystemLoader(ROOT / "webui" / "templates"), autoescape=select_autoescape()
)
# Mirror the filter registered by webui.app so templates render as in production.
TEMPLATES.filters["display_name"] = clean_display_name
ACCOUNTS = [
    dict(account_ref="ref-one", label="测试账号" + "long-name-" * 16, source="account", enabled=True, has_targets=True),
    dict(account_ref="ref-two", label="另一个账号", source="inherited", enabled=False, has_targets=False),
]
PROFILES = {
    "ref-one": dict(revision="rev-one", enabled=True, time="08:30", end_time="21:00",
                    timezone="Asia/Tokyo", send_mode="spread", template_mode="custom", messages=["第一段文本"]),
    "ref-two": dict(revision="rev-two", enabled=False, time="12:00", end_time="24:00",
                    timezone="Asia/Shanghai", send_mode="at_start", template_mode="global", messages=[]),
}


def render(name, path, *, setup_ref=None, **context):
    return TEMPLATES.get_template(name).render(
        asset_url=lambda filename: f"/static/{filename}", current_user="fixture-user", is_admin=False,
        csrf_token="fixture-csrf", request=SimpleNamespace(
            session={"setup_in_progress": bool(setup_ref)}, url=SimpleNamespace(path=path)),
        setup_in_progress=bool(setup_ref), setup_account_ref=setup_ref, **context,
    )


def preferences(ref, *, setup_ref=None):
    account = next((account for account in ACCOUNTS if account["account_ref"] == ref), None)
    return render("personal_streak.html", "/preferences/streak", setup_ref=setup_ref,
                  personal_accounts=ACCOUNTS if ref else [], selected_account=account,
                  preferences=PROFILES.get(ref, {}))


def dashboard():
    return render("dashboard.html", "/", accounts=ACCOUNTS,
                  ops=dict(send_console=dict(summary={}, accounts=[]), task_lock={}, schedule=dict(label="固定时间")),
                  schedule_window_state=lambda: SimpleNamespace(enabled=False))


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport={"width": 390, "height": 844}, timezone_id="America/New_York")
    submissions = []

    def respond(route):
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            return route.abort()
        if url.path == "/preferences/streak":
            if route.request.method == "POST":
                submissions.append(route.request.post_data or "")
                return route.fulfill(json={"ok": True, "message": "已保存", "edit_revision": "rev-three"})
            ref = parse_qs(url.query).get("account_ref", ["ref-one"])[0]
            return route.fulfill(body=preferences(ref), content_type="text/html; charset=utf-8")
        if url.path == "/":
            return route.fulfill(body=dashboard(), content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/") and url.path.removeprefix("/static/") in {"app.css", "editing.js", "app-shell.js"}:
            return route.fulfill(path=STATIC / Path(url.path).name)
        return route.abort()

    page.route("**/*", respond)
    yield page, submissions
    page.close()


def test_navigation_is_discoverable_at_phone_and_desktop_widths(page):
    page, _ = page
    for width in (320, 390, 768, 1280):
        page.set_viewport_size({"width": width, "height": 844})
        page.goto(ORIGIN)
        entry = page.locator("main").get_by_role("link", name="我的续火花")
        expect(entry).to_be_visible()
        assert entry.bounding_box()["y"] < 420
        assert page.locator('.tabbar a[href="/preferences/streak"]').count() == 0
        rail = page.locator('.rail a[href="/preferences/streak"]')
        if width <= 900:
            expect(rail).to_be_hidden()
        else:
            expect(rail).to_be_visible()
        entry.click()
        expect(page.get_by_role("heading", name="选择抖音账号")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for name in ("time", "end_time", "timezone", "send_mode", "template_mode"):
            control = page.locator(f'[name="{name}"]')
            assert control.bounding_box()["height"] >= 44


def test_edit_scope_and_unsaved_switch(page):
    page, submissions = page
    page.goto(f"{ORIGIN}/preferences/streak?account_ref=ref-one")
    picker = page.get_by_label("选择要打开的账号")
    editor = page.locator("form[data-editor-form]")
    expect(picker).to_have_value("ref-one")
    expect(editor.locator('[name=account_ref]')).to_have_value("ref-one")
    expect(editor.locator('[name=timezone]')).to_have_value("Asia/Tokyo")
    expect(editor.locator('[name=send_mode]')).to_have_value("spread")
    expect(editor.locator('[data-editor-review]')).to_have_attribute("href", "/preferences/streak?account_ref=ref-one")
    editor.get_by_label("自定义发送文本").fill("仍未保存")
    picker.select_option("ref-two")
    prompts = []

    def cancel(dialog):
        prompts.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", cancel)
    page.get_by_role("button", name="打开账号设置").click()
    assert "未保存" in prompts[0]
    expect(editor.get_by_label("自定义发送文本")).to_have_value("仍未保存")
    # The picker is a separate GET form; its unsent choice never changes POST scope.
    expect(editor.locator('[name=account_ref]')).to_have_value("ref-one")
    with page.expect_request(lambda request: request.method == "POST"):
        editor.get_by_role("button", name="保存此账号的设置").click()
    expect(editor.locator('[name=edit_revision]')).to_have_value("rev-three")
    assert len(submissions) == 1
    assert "name=\"account_ref\"\r\n\r\nref-one" in submissions[0]
    assert "name=\"csrf_token\"\r\n\r\nfixture-csrf" in submissions[0]
    page.get_by_role("button", name="打开账号设置").click()
    expect(page).to_have_url(f"{ORIGIN}/preferences/streak?account_ref=ref-two")
    expect(editor.locator('[name=account_ref]')).to_have_value("ref-two")
    expect(editor.locator('[name=time]')).to_have_value("12:00")
    expect(editor.locator('[name=end_time]')).to_have_value('23:59')
    expect(editor.locator('[name=end_midnight]')).to_have_count(0)
    expect(editor.locator('[name=send_mode]')).to_have_value("at_start")
    expect(editor.get_by_text("还没有发送目标。", exact=False)).to_be_visible()


def test_message_source_uses_global_or_keeps_custom_draft(page):
    page, _ = page
    page.goto(f"{ORIGIN}/preferences/streak?account_ref=ref-one")
    editor = page.locator("form[data-editor-form]")
    mode = editor.get_by_label("消息模板来源")
    text = editor.locator('textarea[name="messages"]')
    expect(mode).to_have_value("custom")
    expect(text).to_have_value("第一段文本")
    text.fill("只发给此账号")
    mode.select_option("global")
    expect(text).to_be_hidden()
    assert editor.evaluate("f => new FormData(f).get('messages')") == ""
    mode.select_option("custom")
    expect(text).to_be_visible()
    expect(text).to_have_value("只发给此账号")
    assert editor.evaluate("f => new FormData(f).get('messages')") == "只发给此账号"


def test_empty_state_guides_without_offer_to_save(page):
    page, _ = page
    page.goto(f"{ORIGIN}/preferences/streak?account_ref=none")
    # An unknown nonempty ref has choices but never an editable form.
    expect(page.get_by_label("选择要打开的账号")).to_be_visible()
    assert page.locator("form[data-editor-form]").count() == 0
    page.route(f"{ORIGIN}/preferences/streak?empty=1", lambda route: route.fulfill(
        body=preferences(""), content_type="text/html; charset=utf-8"))
    page.goto(f"{ORIGIN}/preferences/streak?empty=1")
    expect(page.get_by_role("heading", name="还没有抖音账号")).to_be_visible()
    expect(page.get_by_role("link", name="添加抖音账号")).to_have_attribute("href", "/login-workspace")
    expect(page.get_by_role("link", name="查看使用引导")).to_have_attribute("href", "/setup?step=3")
    assert page.locator("form[data-editor-form]").count() == 0


def test_return_to_setup_keeps_guide_account_when_editor_profile_differs(page):
    page, _ = page
    page.set_content(preferences("ref-one", setup_ref="guide /+&"))
    expect(page.get_by_role("link", name="返回引导", exact=True)).to_have_attribute(
        "href", "/setup?account_ref=guide+%2F%2B%26")
    expect(page.get_by_role("link", name="返回引导，检查下一步")).to_have_attribute(
        "href", "/setup?step=3&account_ref=guide+%2F%2B%26")
