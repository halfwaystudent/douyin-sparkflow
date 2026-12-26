"""Allowlisted native Creator Center interactive emoji, distinct from text."""

LABELS = ('续火花', '比心', '在干嘛')
# A native item can queue work in the SDK after the page click returns.
# Stay below the browser's read_observer stage timeout; never click again.
RECEIPT_WAIT_SECONDS = 3


def observation_stage(summary):
    """Diagnostic classification; never turn transport activity into delivery."""
    if summary.get('send_response_seen'):
        return 'send_response_observed'
    browser = summary.get('passive_diagnostics') or {}
    if summary.get('send_request_seen'):
        return 'page_send_request_only'
    if browser.get('context_send_requests') or browser.get('context_send_responses'):
        return 'context_send_only'
    return 'no_send_observed'
PRESETS = {f'[互动表情:{name}]': name for name in LABELS}
_TRIGGER = '.messageMsgInputinputAction svg.messageMsgInputiconAction:not(.e2e-send-msg-btn):visible'
_PANEL = '.componentsemojiemojiPanel:visible'


class EmojiUnavailable(RuntimeError):
    def __init__(self):
        super().__init__('interactive_emoji_unavailable')


def label_for(template):
    return PRESETS.get(template) if isinstance(template, str) else None


def configured(config):
    # Only the explicit personal-template scope can opt in. Strings in old
    # templates do not change meaning or reach the interactive sender.
    if config.get('interactiveEmojiTemplates') is not True or config.get('literalMessageTemplates') is not True:
        return False
    strategy = config.get('sendStrategy') or {}
    return any(label_for(t) for t in (strategy.get('messageVariants') or [config.get('messageTemplate')]))


async def open_picker(page, chat_input):
    """Open the observed toolbar smiley; opening never selects an item."""
    composer = page.locator('#sub-app [data-e2e="msg-input"]:visible')
    if await composer.count() != 1 or await page.locator(_PANEL).count() != 0:
        return False
    if not await chat_input.evaluate('e => e.isConnected && !!e.closest(\'[data-e2e="msg-input"]\')'):
        return False
    trigger = composer.locator(_TRIGGER)
    if await trigger.count() != 1:
        return False
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    try:
        await trigger.click(timeout=3000)
        await page.locator(_PANEL).first.wait_for(state='visible', timeout=3000)
    except PlaywrightTimeoutError:
        return False
    return await chat_input.evaluate(r'''input => {
        const panels = [...document.querySelectorAll('.componentsemojiim-saas-modal [role="dialog"] .componentsemojiemojiPanel')]
            .filter(n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible');
        if (panels.length !== 1 || !input.isConnected) return false;
        const icons = [...input.closest('[data-e2e="msg-input"]').querySelectorAll(
            '.messageMsgInputinputAction svg.messageMsgInputiconAction:not(.e2e-send-msg-btn)')]
            .filter(n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible');
        if (icons.length !== 1) return false;
        window.__sparkflowEmojiPicker = {input, panel: panels[0], trigger: icons[0]};
        return true;
    }''')


async def dismiss_picker(page):
    pinned = await page.evaluate_handle('''() => {
        const ref = window.__sparkflowEmojiPicker;
        delete window.__sparkflowEmojiPicker;
        return ref;
    }''')
    try:
        await _close_panel(page, pinned)
    finally:
        await pinned.dispose()


async def _close_panel(page, pinned):
    panel = page.locator(_PANEL)
    if await panel.count():
        await page.keyboard.press('Escape')
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        try:
            await panel.first.wait_for(state='hidden', timeout=1000)
        except PlaywrightTimeoutError:
            # Some SaaS panels ignore Escape. Toggle only the unique smiley
            # while the original editor is still connected and the panel open.
            await page.evaluate(r'''pinned => {
                if (!pinned?.input?.isConnected || !pinned.panel?.isConnected ||
                    !pinned.panel.getClientRects().length || getComputedStyle(pinned.panel).visibility !== 'visible') return;
                const composer = pinned.input.closest('[data-e2e="msg-input"]');
                const icons = composer?.querySelectorAll('.messageMsgInputinputAction svg.messageMsgInputiconAction:not(.e2e-send-msg-btn)');
                if (icons?.length === 1 && icons[0] === pinned.trigger && icons[0].getClientRects().length &&
                    !icons[0].closest('button[type="submit"],.e2e-send-msg-btn')) {
                    icons[0].dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true}));
                }
            }''', pinned)
            await panel.first.wait_for(state='hidden', timeout=1500)


# Integrated into the same synchronous browser evaluation as the conversation
# proof. No request construction, private React callback invocation or text fallback.
CLICK_EXACT_ITEM_JS = r"""
{
    const shown = el => {
        if (!el?.isConnected || !el.getClientRects().length) return false;
        const style = window.getComputedStyle(el);
        return style.display !== 'none' && style.visibility === 'visible';
    };
    if (!['续火花', '比心', '在干嘛'].includes(label) || !shown(input) ||
        !input.closest('#sub-app [data-e2e="msg-input"]')) return false;
    // Closing/reopening or a composer remount invalidates the pinned portal.
    const pinned = window.__sparkflowEmojiPicker;
    const panels = [...document.querySelectorAll('.componentsemojiim-saas-modal [role="dialog"] .componentsemojiemojiPanel')].filter(shown);
    if (panels.length !== 1 || pinned?.panel !== panels[0] || pinned?.input !== input) return false;
    const items = [...panels[0].querySelectorAll('.componentsemojitabPanel > .emojiEmojiItememojiItem')].filter(item => {
        const labelNode = item.querySelector(':scope > .emojiEmojiItememojiItemDesc');
        return shown(item) && shown(labelNode) && labelNode.textContent.trim() === label;
    });
    if (items.length !== 1) return false;
    const item = items[0];
    if (item.querySelectorAll(':scope > .emojiEmojiItememojiItemDesc').length !== 1) return false;
    // The SaaS tile handles the click on the inner image wrapper. A click
    // on its parent cannot bubble down. Older button controls remain valid.
    let action = item;
    if (!item.matches('button[type="button"]')) {
        if (!item.matches('div')) return false;
        const images = item.querySelectorAll(':scope > div:not(.emojiEmojiItememojiItemDesc) > img');
        if (images.length !== 1 || !shown(images[0])) return false;
        action = images[0].parentElement;
    }
    if (!shown(action) || action.closest('[disabled], [aria-disabled="true"], [inert]') ||
            getComputedStyle(action).pointerEvents === 'none') return false;
    const rect = action.getBoundingClientRect();
    const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
    if (!hit || !action.contains(hit)) return false;
    if (pinned.consumed) return false;
    pinned.consumed = true;
    action.click();
    return true;
}
"""
