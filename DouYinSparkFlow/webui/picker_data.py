"""The public-to-owner projection used by the account candidate lists."""

from webui.text_clean import clean_display_name


class _PickerProjection(dict):
    """Public cache fields with a non-enumerated friend-label compatibility view.

    The picker endpoint serializes only candidate names and group ids. Older
    refresh callers still read ``projection["friendItems"]`` directly, so keep
    that lookup available without putting the potentially large label list in
    the JSON payload or equality/key iteration.
    """

    def __init__(self, friends, groups, friend_items):
        super().__init__(friends=friends, groups=groups)
        self._friend_items = friend_items

    def __getitem__(self, key):
        if key == "friendItems":
            return self._friend_items
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key == "friendItems":
            return self._friend_items
        return super().get(key, default)


def _picker_key(name):
    s = str(name or '').replace('\r', ' ').replace('\n', ' ')
    return s.strip() or s


def picker_cache(account, *, include_friend_items=False):
    candidates = account.get("friends_cache") or []
    if not isinstance(candidates, list):
        candidates = []
    keys = []
    for name in candidates:
        if not isinstance(name, str):
            continue
        k = _picker_key(name)
        if k and k not in keys:
            keys.append(k)

    # Unique uid/secUid lookup for labels and special-name display.
    uid_records = {}
    store = account.get('friend_uids') or {}
    if isinstance(store, dict):
        for uid, rec in store.items():
            if not isinstance(rec, dict):
                continue
            raw_nick = str(rec.get('nickname') or '')
            if not raw_nick:
                continue
            # Match both exact raw key and picker_key form
            for k in {raw_nick, _picker_key(raw_nick)}:
                if k in keys:
                    uid_records.setdefault(k, []).append((str(uid), rec))

    friend_items = []
    for k in keys:
        matches = uid_records.get(k) or []
        uids = {u for u, _ in matches if u}
        uid = uids.pop() if len(uids) == 1 else ''
        rec = matches[0][1] if matches else {}
        remark = str(rec.get('remark') or '').strip() if rec else ''
        nick_clean = clean_display_name(k)
        has_visible = bool(str(k).replace('\u200d', '').strip())
        if remark:
            remark_clean = clean_display_name(remark)
            label = f"{remark_clean}（{nick_clean}）" if has_visible and nick_clean != remark_clean else remark_clean
        elif not has_visible:
            label = f"特殊昵称（UID尾号 {uid[-4:]}）" if uid else "特殊昵称"
        else:
            label = nick_clean
        friend_items.append({"key": k, "label": label})

    groups = []
    seen = set()
    for group in account.get("group_cache") or []:
        if not isinstance(group, dict):
            continue
        raw_id = group.get("conversationId")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            continue
        conversation_id = str(raw_id).strip()
        if not conversation_id or conversation_id in seen:
            continue
        seen.add(conversation_id)
        name = group.get("name")
        groups.append({"conversationId": conversation_id, "name": name.strip() if isinstance(name, str) and name.strip() else "未命名群"})
    return _PickerProjection(keys, groups, friend_items)
