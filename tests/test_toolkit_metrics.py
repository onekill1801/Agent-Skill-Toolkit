#!/usr/bin/env python3
"""The toolkit measures itself (repo-steward §14, S1-M c/d/e)."""

import json
import os
import runpy
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
runpy.run_path(os.path.join(_ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import human  # noqa: E402
from agent_skill_toolkit.core import store as S  # noqa: E402
from agent_skill_toolkit.workflows.execution import usage as U  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import metrics as M  # noqa: E402


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tkm-")
        self.work = os.path.join(self.tmp, "work")
        mock.patch.dict(os.environ, {
            "WORK_DIR": self.work, "TOOLKIT_STATE_DIR": self.tmp, "TOOLKIT_ROOT": self.tmp,
            "TOOLKIT_STORE": os.path.join(self.tmp, "toolkit.db"),
            "STEWARD_LEDGER": os.path.join(self.work, "steward", "ledger.db"),
            "STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid")}).start()
        os.makedirs(os.path.join(self.work, "steward"), exist_ok=True)

    def tearDown(self):
        mock.patch.stopall()

    def _close(self, lg, iid, code):
        lg.apply(L.new_op("status", "agent", item_id=iid, to="closed", reason="r", code=code))

    def test_empty_sources_are_unmeasured_not_zero(self):
        m = M.compute(7)
        self.assertFalse(m["ledger"]["measured"])
        self.assertFalse(m["store"]["measured"])
        self.assertFalse(m["daemons"]["measured"])
        self.assertEqual(M.check(m), [])

    def test_ledger_numbers_and_false_alarm_rule(self):
        with L.Ledger() as lg:
            ids = [lg.apply(L.new_op("add", "agent", project="etask", title=f"t{i}"))["id"] for i in range(6)]
            for iid in ids[:4]:
                self._close(lg, iid, "not_a_bug")
            self._close(lg, ids[4], "fixed")
            with human.web_decision("human:test"):
                lg.apply(L.new_op("note", "human:test", item_id=ids[5], text="x"))
        m = M.compute(7)
        lg = m["ledger"]
        self.assertEqual((lg["items_created"], lg["items_closed"]), (6, 5))
        self.assertEqual(lg["close_codes"], {"not_a_bug": 4, "fixed": 1})
        self.assertEqual(lg["false_alarm_rate"], 0.8)
        self.assertEqual(lg["auto_share"], 1.0)                 # the 5 closed had no human event
        self.assertIn("false_alarms", [a["rule"] for a in M.check(m)])

    def test_store_tokens_and_unmeasured_rule(self):
        with S.Store() as st:
            for i in range(5):
                r = U.reserve(st, "", "s", "claude", "sonnet", 60)
                U.settle(st, r["row"], 10, {"tokens_in": 1, "tokens_out": 2, "tokens_cache": 3, "cost_usd": 0.5}
                         if i < 2 else None)
        m = M.compute(7)
        s = m["store"]
        self.assertEqual((s["agent_runs"], s["tokens_in"], s["tokens_out"], s["tokens_cache"]), (5, 2, 4, 6))
        self.assertEqual(s["token_measured_share"], 0.4)
        self.assertEqual(s["cost_usd"], 1.0)
        self.assertIn("tokens_unmeasured", [a["rule"] for a in M.check(m)])

    def test_daemons_window_and_fatal_rule(self):
        p = os.path.join(self.tmp, "temp", "daemon_health.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t))  # noqa: E731
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": iso(now - 3600), "label": "mr_watch", "event": "fatal"}) + "\n")
            f.write(json.dumps({"ts": iso(now - 30 * 86400), "label": "mr_watch", "event": "fatal"}) + "\n")
            f.write("garbage\n")
        m = M.compute(7)
        self.assertEqual(m["daemons"]["fatal"], 1)               # the old one is outside the window
        self.assertIn("daemon_fatal", [a["rule"] for a in M.check(m)])

    def test_cost_up_compares_with_previous(self):
        cur = {"store": {"cost_per_done_task": 2.0}}
        self.assertTrue(M.check(cur, {"store": {"cost_per_done_task": 1.0}}))
        self.assertFalse(M.check(cur, {"store": {"cost_per_done_task": 1.5}}))
        self.assertFalse(M.check(cur, {}))

    def test_snapshot_previous_latest(self):
        a = {"window": {"label": "2026-W48"}, "x": 1}
        b = {"window": {"label": "2026-W49"}, "x": 2}
        M.write_snapshot(a)
        M.write_snapshot(b)
        self.assertEqual(M.latest()["x"], 2)
        self.assertEqual(M.previous("2026-W49")["x"], 1)
        self.assertEqual(M.previous("2026-W48"), {})

    def test_alerts_become_toolkit_items_deduped(self):
        al = [{"rule": "daemon_fatal", "title": "Toolkit: daemon chết", "evidence": "1 lần"}]
        a = M.raise_alerts(al, "2026-W49")
        b = M.raise_alerts(al, "2026-W50")
        self.assertTrue(a[0]["created"])
        self.assertEqual(a[0]["id"], b[0]["id"])                 # same rule = same item, seen again
        with L.Ledger(read_only=True) as lg:
            it = lg.get(a[0]["id"])
        self.assertEqual((it["project"], it["seen_count"], it["fingerprint"]), ("toolkit", 2, "metric:daemon_fatal"))

    def test_dashboard_card_reads_latest(self):
        sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools"))
        import dashboard as D
        self.assertEqual(D.read_toolkit_metrics(), {})
        M.write_snapshot({"window": {"label": "2026-W49", "until": 1}, "ledger": {"false_alarm_rate": 0.5},
                          "store": {"agent_runs": 3}, "daemons": {"fatal": 0}, "feedback": {"records": 0},
                          "alerts": [{"rule": "r", "title": "t", "evidence": "e"}]})
        c = D.read_toolkit_metrics()
        self.assertEqual((c["label"], c["false_alarm_rate"], c["agent_runs"], len(c["alerts"])), ("2026-W49", 0.5, 3, 1))


if __name__ == "__main__":
    unittest.main()
