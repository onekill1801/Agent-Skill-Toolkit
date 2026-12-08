#!/usr/bin/env python3
"""S4 runner switch (repo-steward §4.1, user decision 07/12): two machines, ONE runs. The hub (ubuntu-c) is a
REAL separate process with its own work/, store, ledger and machine id (the SSH call is replaced by running
`runner.py peer <op>` there); the other machine (Windows) runs in this process."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOOLS = os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools")
sys.path.insert(0, TOOLS)
import runner  # noqa: E402  (bootstraps the runtime)
from agent_skill_toolkit.core import store as S  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import runner as R  # noqa: E402


def env_for(base):
    return {"WORK_DIR": os.path.join(base, "work"), "TOOLKIT_STATE_DIR": base,
            "TOOLKIT_STORE": os.path.join(base, "t.db"),
            "STEWARD_LEDGER": os.path.join(base, "work", "steward", "ledger.db"),
            "STEWARD_MACHINE_ID_FILE": os.path.join(base, "mid"),
            "STEWARD_NOTIFY": "file:" + os.path.join(base, "notify.jsonl")}


class Switch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner-")
        self.hub, self.win = os.path.join(self.tmp, "hub"), os.path.join(self.tmp, "win")
        for b in (self.hub, self.win):
            os.makedirs(os.path.join(b, "work", "steward"))
        self.hub_env = dict(os.environ, **env_for(self.hub), PYTHONUTF8="1")
        mock.patch.dict(os.environ, env_for(self.win)).start()
        mock.patch.object(runner, "call_hub", self.call_hub).start()
        self.down = False
        self.hub_py("import runner,argparse;print(runner.cmd_init(argparse.Namespace(hub='ubuntu-c',other='windows')))")
        self.hub_py("from agent_skill_toolkit.workflows.steward import ledger as L;"
                    "L.submit(L.new_op('add','agent:prod_detect',project='etask',title='p95 cao',severity='S2',"
                    "env='prod',evidence='x'))")
        self.assertFalse(runner.cmd_join(type("A", (), {"hub": "ubuntu-c", "as": "windows"})()).get("error"))

    def tearDown(self):
        mock.patch.stopall()

    def hub_py(self, code):
        cp = subprocess.run([sys.executable, "-c", f"import sys;sys.path.insert(0,{TOOLS!r});import runner\n{code}"],
                            env=self.hub_env, capture_output=True, text=True, timeout=120)
        self.assertEqual(cp.returncode, 0, cp.stderr[-2000:])
        return cp.stdout

    def call_hub(self, hub, op, a):
        if self.down:
            return {"error": True, "unreachable": True, "message": "ssh: connect timed out"}
        cp = subprocess.run([sys.executable, os.path.join(TOOLS, "runner.py"), "peer", op], input=json.dumps(a),
                            env=self.hub_env, capture_output=True, text=True, timeout=120)
        return json.loads(cp.stdout.strip().splitlines()[-1])

    def hub_cell(self):
        with open(os.path.join(self.hub, "work", "steward", "runner.json"), encoding="utf-8") as f:
            return json.load(f)

    def hub_claim(self):
        """Can the hub's own worker take a queued task right now?"""
        return json.loads(self.hub_py(
            "import json;from agent_skill_toolkit.core import store as S\n"
            "with S.Store() as st:\n"
            "    t=st.add('review_mr','x-1') if not st.list(kind='review_mr') else None\n"
            "    c=st.claim('w',('review_mr',),60)\n"
            "    print(json.dumps({'claimed':bool(c),'hold':st.runner_hold()}))\n"
            "    c and st.release(c['id'],c['lease_token'])"))

    def items(self, base_env=None):
        with L.Ledger(read_only=True) as lg:
            return {i["title"]: i for i in lg.list(limit=50)}, lg.writer()

    def go_windows(self):
        runner.cmd_switch(type("A", (), {"machine": "windows"})())
        for _ in range(3):
            if self.hub_cell()["runner"] == "windows":
                break
            runner.tick_other("ubuntu-c")

    def test_full_round_trip(self):
        self.assertEqual(self.hub_cell()["runner"], "ubuntu-c")
        self.assertFalse(R.local_state()["runner"])                     # Windows: hub runs
        with S.Store() as st:
            self.assertEqual(st.runner_hold(), [])
        # --- 08:00 / button: hub -> Windows
        self.go_windows()
        cell = self.hub_cell()
        self.assertEqual((cell["runner"], cell["phase"], cell["epoch"]), ("windows", "steady", 2))
        items, w = self.items()
        self.assertIn("p95 cao", items)                                 # the ledger came along
        self.assertEqual((w["machine_id"], w["epoch"]), (L.machine_id(), 2))
        self.assertTrue(R.local_state()["runner"])
        with S.Store() as st:
            self.assertIsNone(st.runner_hold())
        self.assertEqual(self.hub_claim(), {"claimed": False, "hold": []})          # hub worker stands still
        # --- hub detector writes while Windows holds the ledger: outbox -> next sync -> Windows ledger
        out = self.hub_py("from agent_skill_toolkit.workflows.steward import ledger as L;"
                          "print(L.submit(L.new_op('add','agent:prod_detect',project='etask',title='5xx tăng',"
                          "severity='S1',env='prod',evidence='y'))['applied'])")
        self.assertEqual(out.strip(), "False")
        r = runner.tick_other("ubuntu-c", now=time.time() + runner.SYNC_EVERY_S + 1)
        self.assertEqual(r["synced"]["got"], 1)
        self.assertIn("5xx tăng", self.items()[0])
        # the hub's read copy is refreshed too (dashboard on the hub)
        hub_titles = self.hub_py("from agent_skill_toolkit.workflows.steward import ledger as L\n"
                                 "with L.Ledger(read_only=True) as lg: print(sorted(i['title'] for i in lg.list()))")
        self.assertIn("5xx tăng", hub_titles)
        # --- 18:00 / button: Windows -> hub
        runner.cmd_switch(type("A", (), {"machine": "ubuntu-c"})())
        for _ in range(3):
            if self.hub_cell()["runner"] == "ubuntu-c":
                break
            runner.tick_other("ubuntu-c")
        cell = self.hub_cell()
        self.assertEqual((cell["runner"], cell["phase"], cell["epoch"]), ("ubuntu-c", "steady", 3))
        self.assertFalse(R.local_state()["runner"])
        _, w = self.items()
        self.assertNotEqual(w["machine_id"], L.machine_id())                       # Windows copy is read-only
        self.assertEqual(L.submit(L.new_op("note", "agent:x", item_id=self.items()[0]["p95 cao"]["id"],
                                           text="từ windows"))["applied"], False)
        runner.tick_other("ubuntu-c", now=time.time() + 2 * runner.SYNC_EVERY_S + 2)
        notes = self.hub_py("from agent_skill_toolkit.workflows.steward import ledger as L\n"
                            "with L.Ledger(read_only=True) as lg:\n"
                            "    i=[x for x in lg.list() if x['title']=='p95 cao'][0]\n"
                            "    print([e['data'].get('text') for e in lg.events(i['id']) if e['op']=='note'])")
        self.assertIn("từ windows", notes)
        self.assertEqual(self.hub_claim()["claimed"], True)                         # hub works again
        with open(os.path.join(self.win, "notify.jsonl"), encoding="utf-8") as f:
            sent = [json.loads(x)["key"] for x in f]
        self.assertEqual(len([k for k in sent if k.startswith("runner:done:")]), 2)

    def test_drain_waits_for_an_open_steward_pipeline(self):
        self.hub_py("from agent_skill_toolkit.core import store as S\n"
                    "with S.Store() as st: st.add('steward_deliver','etask#I-1@abc',data={'item_id':'etask#I-1'})")
        runner.cmd_switch(type("A", (), {"machine": "windows"})())
        r = runner.tick_other("ubuntu-c")
        self.assertFalse(r["drain"]["ready"])
        self.assertEqual(self.hub_cell()["phase"], "draining")
        # while draining the hub may still finish that pipeline, but takes nothing else
        held = json.loads(self.hub_py("import json;from agent_skill_toolkit.core import store as S\n"
                                      "with S.Store() as st: print(json.dumps(st.runner_hold()))"))
        self.assertEqual(held, list(R.DRAIN_KINDS))
        self.assertFalse(R.local_state()["runner"])                                 # nobody new runs on Windows
        # past DRAIN_MAX_S: leftovers cancelled (never silently dropped) and the switch completes
        cell = self.hub_cell()
        cell["handoff"]["started"] -= R.DRAIN_MAX_S + 5
        with open(os.path.join(self.hub, "work", "steward", "runner.json"), "w", encoding="utf-8") as f:
            json.dump(cell, f)
        runner.tick_other("ubuntu-c")
        self.assertEqual(self.hub_cell()["runner"], "windows")
        st = self.hub_py("from agent_skill_toolkit.core import store as S\n"
                         "with S.Store() as st: print(st.list(kind='steward_deliver')[0]['status'])")
        self.assertEqual(st.strip(), "cancelled")

    def test_hub_unreachable_keeps_runner_and_stale_mirror_stops(self):
        self.go_windows()
        self.down = True
        r = runner.tick_other("ubuntu-c")
        self.assertIn("hub_error", r)
        self.assertTrue(R.local_state()["runner"])                    # fresh mirror: keep running
        cell = R.read_cell()
        cell["mirrored"] -= R.MIRROR_TTL_S + 1
        R.write_cell(cell)
        self.assertFalse(R.local_state()["runner"])                   # can not read the cell => stop (fail-safe)
        runner.tick_other("ubuntu-c")
        with S.Store() as st:
            self.assertEqual(st.runner_hold(), [])

    def test_switch_to_an_absent_machine_is_kept_and_alerted(self):
        # hub alone: schedule says windows (a manual switch until the next boundary), windows never ticks
        self.hub_py("import runner,argparse;runner.cmd_switch(argparse.Namespace(machine='windows'))")
        later = time.time() + runner.ALERT_AFTER_S + 60
        out = json.loads(self.hub_py(f"import runner,json;print(json.dumps(runner.tick_hub(now={later})))"))
        self.assertEqual(self.hub_cell()["runner"], "ubuntu-c")                    # no grab, no switch
        self.assertTrue(out["alert"]["sent"])
        with open(os.path.join(self.hub, "notify.jsonl"), encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("giữ nguyên", txt)


class Pure(unittest.TestCase):
    def test_schedule(self):
        mon_9 = time.mktime((2026, 12, 7, 9, 0, 0, 0, 0, -1))
        mon_19 = time.mktime((2026, 12, 7, 19, 0, 0, 0, 0, -1))
        sat_10 = time.mktime((2026, 12, 12, 10, 0, 0, 0, 0, -1))
        self.assertEqual(R.scheduled({}, mon_9), "windows")
        self.assertEqual(R.scheduled({}, mon_19), "ubuntu-c")
        self.assertEqual(R.scheduled({}, sat_10), "ubuntu-c")
        nb = R.next_boundary({}, mon_9)
        self.assertEqual(time.localtime(nb)[3:5], (18, 0))
        c = {"machines": {"windows": "a", "ubuntu-c": "b"}, "schedule": {}}
        w = R.set_want(c, "ubuntu-c", "me", now=mon_9)
        self.assertEqual(R.desired(w, mon_9 + 60)["machine"], "ubuntu-c")
        self.assertEqual(R.desired(w, nb + 60)["machine"], "ubuntu-c")              # after 18:00 the schedule agrees
        self.assertEqual(R.desired(w, time.mktime((2026, 12, 8, 9, 0, 0, 0, 0, -1)))["machine"], "windows")

    def test_no_cell_is_single_machine(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env_for(d)):
            self.assertTrue(R.local_state()["runner"])
            self.assertTrue(R.is_runner())

    def test_dashboard_shows_runner_and_switches(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env_for(d)):
            os.makedirs(os.path.join(d, "work", "steward"))
            R.write_cell({"hub": "ubuntu-c", "runner": "ubuntu-c", "epoch": 1, "phase": "steady",
                          "machines": {"ubuntu-c": L.machine_id(), "windows": "m-win"}, "schedule": {}})
            import dashboard as DB
            v = DB.read_runner()
            self.assertEqual((v["runner"], v["machines"], v["this"]["runner"]), ("ubuntu-c", ["ubuntu-c", "windows"], True))
            res = DB.do_steward({"action": "machine", "machine": "windows"})
            self.assertEqual(res["runner"]["desired"]["machine"], "windows")
            self.assertEqual(R.read_cell()["want"]["by"], "human:dashboard")
            with self.assertRaises(ValueError):                                  # unknown machine -> 400
                DB.do_steward({"action": "machine", "machine": "mac"})

    def test_bad_hold_value_claims_nothing(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env_for(d)):
            with S.Store() as st:
                st.add("review_mr", "x")
                st.set_setting("runner_hold", "{broken")
                self.assertEqual(st.runner_hold(), [])
                self.assertFalse(st.claim("w", ("review_mr",), 60))
                st.clear_runner_hold()
                self.assertTrue(st.claim("w", ("review_mr",), 60))


if __name__ == "__main__":
    unittest.main()
