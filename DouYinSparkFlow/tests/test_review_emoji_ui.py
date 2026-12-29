"""Offline browser coverage for opt-in personal interaction emoji presets."""

from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect

from tests.test_personal_account_layout import ORIGIN, browser, page, preferences


PRESETS = ("续火花", "比心", "在干嘛")
TOKENS = tuple(f"[互动表情:{name}]" for name in PRESETS)
URL = f"{ORIGIN}/preferences/streak?account_ref=ref-one"


def test_presets_append_dedicated_lines_and_mark_the_editor_dirty_on_mobile(page):
    page, submissions = page
    page.set_viewport_size({"width": 320, "height": 844})
    page.goto(URL)
    page.get_by_label("添加候选类型").select_option("interactive")
    expect(page.locator("[data-template-bulk]")).to_have_attribute("open", "")
    group = page.get_by_role("group", name="添加独立互动表情")
    text = page.get_by_label("自定义发送文本或互动表情")
    state = page.locator("[data-editor-state]")
    expect(group.get_by_role("button")).to_have_text(list(PRESETS))
    expect(text).to_have_value("第一段文本")
    expect(state).to_be_empty()
    help_text = page.locator("#personal-template-kind-help")
    expect(help_text).to_contain_text("入口不可用时，不改发文字")
    expect(help_text).to_contain_text("结果不明时不自动重发")
    expect(page.locator("#personal-messages-help")).to_contain_text("每次只发送一条候选")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # A selection in existing text must not be replaced by a preset.
    text.evaluate("el => el.setSelectionRange(0, 3)")
    first = group.get_by_role("button", name=PRESETS[0], exact=True)
    assert first.bounding_box()["height"] >= 44
    first.focus()
    first.press("Enter")
    expect(text).to_have_value(f"第一段文本\n{TOKENS[0]}")
    expect(state).to_have_text("有未保存修改")
    expect(page.locator("[data-personal-emoji-status]")).to_have_text("已添加「续火花」，保存后才生效。")

    # An existing trailing newline is reused, without a blank candidate.
    text.fill(f"第一段文本\n{TOKENS[0]}\n")
    for name in PRESETS[1:]:
        button = group.get_by_role("button", name=name, exact=True)
        assert button.bounding_box()["height"] >= 44
        button.click()
    expected = "\n".join(("第一段文本", *TOKENS))
    expect(text).to_have_value(expected)
    assert submissions == []

    mode = page.get_by_label("消息模板来源")
    mode.select_option("global")
    expect(group).to_be_hidden()
    assert page.locator("form[data-editor-form]").evaluate("form => new FormData(form).get('messages')") == ""
    mode.select_option("custom")
    expect(group).to_be_visible()
    expect(text).to_have_value(expected)
    expect(state).to_have_text("有未保存修改")
    assert submissions == []


def test_custom_editor_starts_open_and_collapses_on_the_first_click(page):
    page, _ = page
    page.goto(URL)
    summary = page.locator("[data-template-bulk] summary")
    text = page.get_by_label("自定义发送文本或互动表情")
    expect(text).to_be_visible()
    summary.click()
    expect(text).to_be_hidden()
    # Let the queued toggle event run: it must not reopen the editor.
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => setTimeout(done, 50)))")
    expect(text).to_be_hidden()
    summary.click()
    expect(text).to_be_visible()


@pytest.mark.parametrize(
    ("draft", "expected"),
    [("", TOKENS[1]), ("\n".join(f"文本 {i}" for i in range(20)), None), ("x" * 10018, None)],
    ids=("empty", "candidate-limit", "maxlength"),
)
def test_append_from_empty_or_keep_draft_at_limit(page, draft, expected):
    page, submissions = page
    page.goto(URL)
    text = page.get_by_label("自定义发送文本或互动表情")
    page.get_by_label("添加候选类型").select_option("interactive")
    expect(page.locator("[data-template-bulk]")).to_have_attribute("open", "")
    text.fill(draft)
    page.get_by_role("button", name="比心", exact=True).click()
    expect(text).to_have_value(draft if expected is None else expected)
    if expected is None:
        expect(page.locator("[data-personal-emoji-status]")).to_contain_text("模板已达上限")
    assert submissions == []


def test_manual_syntax_without_javascript_uses_existing_form(browser):
    page = browser.new_page(java_script_enabled=False)
    submissions = []

    def respond(route):
        if route.request.url == URL:
            return route.fulfill(body=preferences("ref-one"), content_type="text/html; charset=utf-8")
        if route.request.url == f"{ORIGIN}/preferences/streak" and route.request.method == "POST":
            submissions.append(parse_qs(route.request.post_data or ""))
            return route.fulfill(body="offline fixture")
        return route.abort()

    try:
        page.route("**/*", respond)
        page.goto(URL)
        expect(page.locator("[data-personal-emoji-presets]")).to_be_hidden()
        expect(page.locator("#personal-emoji-help code")).to_have_text(["[API]", *TOKENS])
        text = page.get_by_label("自定义发送文本或互动表情")
        expect(text).to_have_value("第一段文本")
        text.fill(f"第一段文本\n{TOKENS[2]}")
        page.get_by_role("button", name="保存此账号的设置").click()
        assert len(submissions) == 1
        assert submissions[0]["messages"] == [f"第一段文本\r\n{TOKENS[2]}"]
    finally:
        page.close()
