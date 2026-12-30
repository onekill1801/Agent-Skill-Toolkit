#!/usr/bin/env python3
"""chat_digest: phạm vi theo accept của auto_reply, con trỏ chống trùng/sự kiện sửa tin cũ, đọc bù REST,
một lượt tổng hợp: trùng ⇒ ghi chú việc cũ, mới ⇒ ghi sổ, fyi ⇒ chỉ báo; hàng đợi chỉ xoá khi xong."""

import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "tchat-automation", "tools"))
import chat_digest as D  # noqa: E402

ME, BOSS, OTHER = "me1", "u-boss", "u-other"
CFG = {"accept_users": [{"id": BOSS, "label": "Boss", "scope": "dm"}],
       "accept_groups": [{"id": "G-team", "label": "Team"}], "ignore_groups": [], "ignore_users": []}


def msg(gid, inc, sender, text, dm=False, name="X"):
    return {"groupId": gid, "messageIdInc": inc, "senderId": sender, "type": "TEXT", "content": text,
            "user": {"displayName": sender}, "group": {"isDirectChat": dm, "name": name}}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="cd-")
        self.old = (D.DIR, D.PENDING, D.STATE, D.DIGEST)
        D.DIR = self.d
        D.PENDING, D.STATE, D.DIGEST = (os.path.join(self.d, n) for n in ("p.jsonl", "s.json", "d.md"))
        self.st = {"conv": {}, "last_flush": 0}

    def tearDown(self):
        D.DIR, D.PENDING, D.STATE, D.DIGEST = self.old
        shutil.rmtree(self.d, ignore_errors=True)


class TakeTest(Base):
    def test_scope_rules(self):
        self.assertTrue(D.take(msg("DM-boss", 5, BOSS, "API x đọc DB hay ES?", dm=True), ME, self.st, CFG, live=False))
        self.assertFalse(D.take(msg("G-team2", 1, BOSS, "trong nhóm khác"), ME, self.st, CFG, live=False))  # dm-only
        self.assertTrue(D.take(msg("G-team", 9, OTHER, "deploy lỗi"), ME, self.st, CFG, live=False))
        self.assertFalse(D.take(msg("DM-other", 2, OTHER, "hi", dm=True), ME, self.st, CFG, live=False))
        self.assertEqual([(i["gid"], i["inc"]) for i in D.read_pending()], [("DM-boss", 5), ("G-team", 9)])

    def test_cursor_skips_repeats_and_edit_events(self):
        m = msg("G-team", 9, OTHER, "deploy lỗi")
        self.assertTrue(D.take(m, ME, self.st, CFG, live=False))
        self.assertFalse(D.take(m, ME, self.st, CFG, live=False))                       # cùng tin lần 2
        self.assertFalse(D.take(msg("G-team", 7, OTHER, "sửa tin cũ"), ME, self.st, CFG, live=False))
        self.assertFalse(D.take(msg("G-team", 10, ME, "ok để anh xem"), ME, self.st, CFG, live=False))
        self.assertEqual(self.st["conv"]["G-team"]["cursor"], 10)                         # tin của mình đẩy con trỏ
        self.assertEqual(len(D.read_pending()), 1)

    def test_catch_up_uses_state_for_dm_scope(self):
        D.take(msg("DM-boss", 5, BOSS, "câu 1", dm=True), ME, self.st, CFG, live=False)
        rest = [{"groupId": "DM-boss", "messageIdInc": i, "senderId": BOSS, "type": "TEXT", "content": f"bù {i}",
                 "user": {"displayName": "Boss"}} for i in (5, 6, 7)]
        old = D.fetch_since
        D.fetch_since = lambda gid, cur: [m for m in rest if m["messageIdInc"] > cur]
        try:
            self.assertEqual(D.catch_up(ME, self.st, CFG), 2)
        finally:
            D.fetch_since = old
        p = D.read_pending()
        self.assertEqual([i["inc"] for i in p], [5, 6, 7])
        self.assertFalse(p[-1]["live"])


class FlushTest(Base):
    def test_dup_noted_new_added_fyi_only_reported(self):
        for i, t in ((1, "notify chậm lại rồi"), (2, "xem giúp log etask 500"), (3, "mai nghỉ lễ nhé")):
            D.take(msg("G-team", i, OTHER, t), ME, self.st, CFG, live=False)
        D.save_state(self.st)
        calls = []

        def fake_agentkit(args, stdin=None):
            calls.append((args, stdin))
            if args[:2] == ["issues", "list"]:
                return [{"id": "notify#I-1", "project": "notify-central", "status": "open", "title": "notify chậm"}]
            if args[:2] == ["issues", "add"]:
                return {"id": "etask#I-new"}
            return {"sent": True}

        res = [{"kind": "wait", "summary": "notify chậm", "who": "X", "refs": ["G-team#1"],
                "duplicate_of": "notify#I-1", "waiting_for": "đo lại", "priority": "vừa"},
               {"kind": "answer_now", "summary": "log etask 500", "who": "X", "refs": ["G-team#2"],
                "duplicate_of": "", "project": "etask", "priority": "cao", "bot_answered": True},
               {"kind": "fyi", "summary": "nghỉ lễ", "who": "X", "refs": ["G-team#3"], "duplicate_of": ""}]
        old = (D._agentkit, D.run_claude)
        D._agentkit, D.run_claude = fake_agentkit, lambda prompt: (json.loads(json.dumps(res)), None)
        try:
            out = D.flush("Chung", push_telegram=True)
        finally:
            D._agentkit, D.run_claude = old
        self.assertEqual(out, {"messages": 3, "items": 3})
        kinds = [c[0][:2] for c in calls]
        self.assertIn(["issues", "note"], kinds)
        adds = [c[0] for c in calls if c[0][:2] == ["issues", "add"]]
        self.assertEqual(len(adds), 1)
        self.assertIn("chat:G-team:2", adds[0])
        self.assertIn("S2", adds[0])
        tg = [c[1] for c in calls if c[0][:2] == ["steward_notify", "send"]][0]
        self.assertIn("Cần bạn / đang chờ", tg)
        self.assertIn("trùng notify#I-1", tg)
        self.assertIn("bot đã trả lời", tg)
        self.assertEqual(D.read_pending(), [])

    def test_claude_error_keeps_queue(self):
        D.take(msg("G-team", 1, OTHER, "xem giúp"), ME, self.st, CFG, live=False)
        old = (D._agentkit, D.run_claude)
        D._agentkit, D.run_claude = (lambda a, s=None: []), (lambda p: (None, "quota"))
        try:
            out = D.flush("Chung")
        finally:
            D._agentkit, D.run_claude = old
        self.assertTrue(out.get("error"))
        self.assertEqual(len(D.read_pending()), 1)

    def test_parse_rejects_bad_kinds(self):
        out = D.parse('xx [{"kind":"wait","summary":"a","refs":[1]},{"kind":"bogus","summary":"b"}] yy')
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["refs"], ["1"])


if __name__ == "__main__":
    unittest.main()
