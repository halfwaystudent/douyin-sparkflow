"""Display-only nickname cleanup for Douyin custom PUA glyphs and zero-width noise.

Never used for storage keys, target matching, or form values — only UI text.
"""
import re

_PUA_RE = re.compile(r'[\uE000-\uF8FF\U000F0000-\U0010FFFF]+')
_NOISE_RE = re.compile(r'[\u200B\uFEFF\uFFFD]+')


def clean_display_name(value):
    raw = str(value or '')
    s = _PUA_RE.sub('', raw)
    s = _NOISE_RE.sub('', s)
    s = s.strip()
    if not s and raw:
        return '好友(特殊昵称)'
    if not s.replace('\u200d', '').strip():
        return '好友(特殊昵称)' if raw else ''
    return s
