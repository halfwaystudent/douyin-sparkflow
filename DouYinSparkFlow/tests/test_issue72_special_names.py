import json
import subprocess
import unittest
from unittest.mock import patch

from core import friend_identity, streak_state
from webui import app as app_module, ops, v3view
from webui.lite import binding_stamp
from webui.picker_data import picker_cache

ZWJ_NAME = '\u200d        \u200d'  # trimmed outer newline from issue string
ISSUE_RAW = '\u200d        \u200d\n'


class Issue72SpecialNamesTests(unittest.TestCase):
    def test_user_detail_parser_keeps_pure_zwj_nickname_and_remark(self):
        payload = {
            "status_code": 0,
            "user_list": [
                {"user_id": "700000000001", "user": {"nickname": ISSUE_RAW, "SecretUseId": "MS4wSecA", "remark_name": "特殊备注A"}},
                {"user_id": "700000000002", "user": {"nickname": "正常好友", "SecretUseId": "MS4wSecB"}},
            ],
        }
        entries, err = friend_identity.parse_user_detail_payload(payload)
        self.assertEqual("", err)
        self.assertEqual(2, len(entries))
        self.assertEqual("700000000001", entries[0]["uid"])
        self.assertEqual("特殊备注A", entries[0].get("remark"))
        self.assertIn("700000000002", [e["uid"] for e in entries])

    def test_two_distinct_special_names_bind_distinct_uids_without_collision(self):
        t1 = '\u200d   \u200d'
        t2 = '\u200d          \u200d'
        acc = {
            "account_ref": "r1", "unique_id": "123", "targets": [t1, t2],
            "friends_cache": [t1, t2],
        }
        uids = {"u1": {"nickname": t1, "secUid": "sec-1"}, "u2": {"nickname": t2, "secUid": "sec-2"}}
        acc["friend_uids"] = uids
        b1 = streak_state.target_uid_binding(acc, t1)
        b2 = streak_state.target_uid_binding(acc, t2)
        self.assertEqual("u1", b1.get("uid"))
        self.assertEqual("u2", b2.get("uid"))
        self.assertNotEqual(b1, b2)

    def test_reconcile_binds_and_marks_found_for_pure_whitespace_target(self):
        t = '\u200d     \u200d'
        acc = {
            "account_ref": "r2", "unique_id": "124", "username": "测试号",
            "targets": [t], "friends_cache": [t], "target_uid_bindings": {}, "target_refs": {},
        }
        entries = [{"uid": "700000000099", "nickname": t, "secUid": "sec-special-99"}]
        res = friend_identity.reconcile_targets(acc, entries, scan_complete=True, scanned_names=[t])
        b = streak_state.target_uid_binding(acc, t)
        self.assertTrue(b.get("uid"), f"expected binding, got reconcile={res} acc_keys={list(acc.keys())}")
        self.assertEqual("700000000099", b["uid"])
        rows = [r for r in res["targets"] if not r.get("kind") or r.get("kind") != "group"]
        self.assertEqual("found", rows[0]["status"], res)
        # Patrol / target ref resolves to stable peer/sec ref
        ref = streak_state.resolve_target_ref(acc, t)
        self.assertTrue(ref and ref.startswith(("sec:", "peer:")), ref)
        # Stamp matches route canonical hash
        stamp = binding_stamp(acc, t)
        self.assertTrue(stamp and len(stamp) == 64, stamp)

    def test_picker_cache_preserves_special_key_and_readable_label(self):
        t = '\u200d        \u200d'
        acc = {
            "friends_cache": [t, " 正常 "],
            "friend_uids": {"u900012345": {"nickname": t, "secUid": "secX"}, "u8888": {"nickname": "正常", "secUid": "secY"}},
        }
        out = picker_cache(acc)
        self.assertIn(t, out["friends"])
        self.assertIn("正常", out["friends"])
        labels = {it["key"]: it["label"] for it in out["friendItems"]}
        self.assertIn("2345", labels[t])

    def test_home_cleans_visible_names_but_submits_the_raw_target(self):
        raw = "阿柚\ue001"
        accounts = [{"account_ref": "r1", "unique_id": "123", "username": "主号", "targets": [raw]}]
        with patch.object(ops, "get_userData", return_value=accounts), \
                patch.object(ops, "get_schedule_snapshot", return_value={}), \
                patch.object(ops, "task_run_lock_status", return_value={"running": False}):
            snapshot = ops.get_send_console_snapshot()
            view = v3view.dashboard_view(accounts, snapshot, {}, False)
        view["groups"][0]["targetRows"][0]["canRetry"] = True
        html = app_module.templates.env.get_template("dashboard.html").render(
            today_view=view, accounts=accounts, ops={"send_console": snapshot, "task_lock": {}},
            principal={"username": "demo", "role": "admin"}, is_admin=True, csrf_token="fixture",
        )
        self.assertIn("<h3>阿柚</h3>", html)
        self.assertIn("<b>阿柚</b>", html)
        self.assertIn('aria-label="查看 阿柚 的发送状态"', html)
        # Sending still matches on the stored nickname, never the cleaned label.
        self.assertIn(f'name="target" value="{raw}"', html)
        self.assertEqual(html.count(raw), html.count(f'name="target" value="{raw}"'))

    def test_guard_js_function_strings_parse_cleanly(self):
        from core import friend_chat_guard as g
        for src in (g._SELECT, g._VERIFY):
            r = subprocess.run(
                ["node", "-e", "let s='';process.stdin.on('data',d=>s+=d);process.stdin.on('end',()=>{const f=eval('('+s+')');if(typeof f!=='function')process.exit(2);console.log('JS_OK')});"],
                input=src, text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertIn("JS_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
