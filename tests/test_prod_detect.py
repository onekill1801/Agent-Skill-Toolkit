#!/usr/bin/env python3
"""Group ④ detection rules over hourly prod snapshots (repo-steward S1)."""

import datetime as dt
import json
import os
import runpy
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
runpy.run_path(os.path.join(_ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.workflows.steward import detect as D  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402

VN = D.VN
NOW = dt.datetime(2026, 12, 9, 10, 30, tzinfo=VN)           # a Wednesday


def ing(req=1000, p95=0.5, e5=2, paths=None):
    return {"requests": req, "p95": p95, "5xx": e5, "by_path_raw": paths or {}}


def rec(day, hour, ingress=None, logs=None, kube=None, kafka=None):
    r = {"hour": f"2026-12-{day:02d} {hour:02d}:00"}
    r["ingress"] = ingress if ingress is not None else ing()
    if logs is not None:
        r["app_logs"] = {"kinds": logs}
    if kube is not None:
        r["kube"] = kube
    if kafka is not None:
        r["kafka"] = kafka
    return r


def history(hour_fn, days=(2, 3, 4)):
    """Baseline weekdays 02–04/12 (Wed–Fri) for hours 7–9 + today's 7–9."""
    out = []
    for d in days:
        for h in (7, 8, 9):
            out.append(hour_fn(d, h, base=True))
    for h in (7, 8, 9):
        out.append(hour_fn(9, h, base=False))
    return out


def rules(res):
    return sorted({(d["rule"], d["severity"]) for d in res["detections"]})


class DetectTest(unittest.TestCase):
    def check(self, recs, **kw):
        return D.check_service("svc", recs, kw.get("deploys", []), now=kw.get("now", NOW))

    def test_quiet_when_like_baseline(self):
        res = self.check(history(lambda d, h, base: rec(d, h)))
        self.assertEqual(res["detections"], [])

    def test_no_baseline_no_alarm(self):
        res = self.check([rec(9, h, ing(p95=9, e5=500)) for h in (7, 8, 9)])
        self.assertEqual(res["detections"], [])

    def test_5xx_needs_two_of_three_hours(self):
        one = history(lambda d, h, base: rec(d, h, ing(e5=2 if base or h != 9 else 80)))
        self.assertEqual(self.check(one)["detections"], [])
        two = history(lambda d, h, base: rec(d, h, ing(e5=2 if base or h == 7 else 80)))
        self.assertEqual(rules(self.check(two)), [("5xx", "S1")])        # 8 % > 5 % -> S1
        mild = history(lambda d, h, base: rec(d, h, ing(e5=2 if base or h == 7 else 20)))
        self.assertEqual(rules(self.check(mild)), [("5xx", "S2")])

    def test_p95_regression_with_deploy(self):
        recs = history(lambda d, h, base: rec(d, h, ing(p95=0.5 if base else 2.0)))
        dep = [{"at": "2026-12-09T06:12:00+07:00", "image": "0.300.45"}]
        res = self.check(recs, deploys=dep)
        self.assertEqual(rules(res), [("p95", "S2")])
        self.assertIn("0.300.45", res["detections"][0]["evidence"])
        self.assertEqual(res["detections"][0]["fingerprint"], "detect:svc:p95")    # no hour: dedupes

    def test_p95_evidence_names_the_apis(self):
        fast = {"/api/a": {"requests": 500, "p95": 0.3}, "/api/b": {"requests": 400, "p95": 0.4},
                "/api/rare": {"requests": 5, "p95": 30}}
        slow = {"/api/a": {"requests": 500, "p95": 4.0}, "/api/b": {"requests": 400, "p95": 0.4},
                "/api/new": {"requests": 50, "p95": 2.0}, "/api/rare": {"requests": 5, "p95": 30}}
        recs = history(lambda d, h, base: rec(d, h, ing(p95=0.5 if base else 2.0, paths=fast if base else slow)))
        ev = next(d for d in self.check(recs)["detections"] if d["rule"] == "p95")["evidence"]
        self.assertIn("/api/a p95 4.00 s (nền 0.30 s, 500 req)", ev)
        self.assertIn("/api/new p95 2.00 s (nền mới", ev)
        self.assertLess(ev.index("/api/a"), ev.index("/api/new"))
        self.assertNotIn("/api/b", ev)
        self.assertNotIn("/api/rare", ev)

    def test_low_traffic_is_ignored(self):
        recs = history(lambda d, h, base: rec(d, h, ing(req=1000 if base else 50, p95=0.5 if base else 9)))
        self.assertEqual(self.check(recs)["detections"], [])

    def test_slow_path(self):
        fast = {"/api/x": {"requests": 100, "p95": 0.4}}
        slow = {"/api/x": {"requests": 100, "p95": 3.0}}
        recs = history(lambda d, h, base: rec(d, h, ing(paths=fast if base or h != 9 else slow)))
        res = self.check(recs)
        self.assertEqual(rules(res), [("path", "S3")])
        self.assertEqual(res["detections"][0]["fingerprint"], "detect:svc:path:/api/x")

    def test_logs_new_spike_and_ignored(self):
        def mk(d, h, base):
            k = {"error": 100, "npe": 0, "measure": 10, "lock_wait": 2}
            if not base and h == 9:
                k = {"error": 100, "npe": 12, "measure": 9999, "lock_wait": 50}
            return rec(d, h, logs=k)
        self.assertEqual(rules(self.check(history(mk))), [("log_new", "S2"), ("log_spike", "S3")])

    def test_generic_error_kind_needs_volume_to_be_new(self):
        def mk(d, h, base):
            return rec(d, h, logs={"error": 0 if base or h != 9 else 13})
        self.assertEqual(self.check(history(mk))["detections"], [])

    def test_pods_not_ready_and_restart(self):
        def mk(d, h, base):
            pods = [{"name": "a", "restarts": 0}, {"name": "b", "restarts": 0}]
            k = {"replicas": 2, "ready": 2, "image": "1", "pods": pods}
            if not base and h == 9:
                k = {"replicas": 2, "ready": 1, "image": "1",
                     "pods": [{"name": "a", "restarts": 1, "last_terminated": {"reason": "OOMKilled", "exitCode": 137}},
                              {"name": "b", "restarts": 0}]}
            return rec(d, h, kube=k)
        res = self.check(history(mk))
        self.assertEqual(rules(res), [("pods", "S2")])
        ev = " ".join(d["evidence"] for d in res["detections"])
        self.assertIn("OOMKilled", ev)
        self.assertEqual(len(res["detections"]), 2)

    def test_kafka_lag_growing(self):
        lags = {7: 10, 8: 2000, 9: 9000}
        recs = history(lambda d, h, base: rec(d, h, kafka={"topics": [
            {"topic": "t", "group": "g", "lag_total": 5 if base else lags[h]}]}))
        self.assertEqual(rules(self.check(recs)), [("kafka_lag", "S2")])

    def test_collector_blind_and_stale_go_to_toolkit(self):
        recs = history(lambda d, h, base: rec(d, h, ingress={"error": "URLError refused"} if not base else None))
        res = self.check(recs)
        self.assertEqual([(d["rule"], d["project"]) for d in res["detections"]], [("collector", "toolkit")])
        res = self.check(history(lambda d, h, base: rec(d, h)), now=NOW + dt.timedelta(hours=6))
        self.assertEqual([(d["rule"], d["project"]) for d in res["detections"]], [("stale", "toolkit")])

    def test_weekend_falls_back_to_weekdays(self):
        sat = dt.datetime(2026, 12, 12, 10, 30, tzinfo=VN)
        recs = [rec(d, h, ing(p95=0.5)) for d in (9, 10, 11) for h in (7, 8, 9)]
        recs += [rec(12, h, ing(p95=3.0)) for h in (7, 8, 9)]
        self.assertEqual(rules(self.check(recs, now=sat)), [("p95", "S2")])

    def test_files_and_apply_to_ledger(self):
        tmp = tempfile.mkdtemp(prefix="det-")
        with mock.patch.dict(os.environ, {"WORK_DIR": tmp, "STEWARD_LEDGER": os.path.join(tmp, "steward", "l.db"),
                                          "STEWARD_MACHINE_ID_FILE": os.path.join(tmp, "mid")}):
            d = os.path.join(tmp, "metrics", "etask-stats")
            os.makedirs(d)
            recs = history(lambda dd, h, base: rec(dd, h, ing(p95=0.5 if base else 2.0)))
            for r in recs:
                with open(os.path.join(d, r["hour"][:10] + ".jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps(r) + "\n")
                    f.write("not json\n")
            res = D.run(now=NOW)
            self.assertEqual([r["service"] for r in res], ["etask-stats"])
            a = D.apply(res)
            b = D.apply(D.run(now=NOW))
            self.assertEqual(a[0]["id"], b[0]["id"])
            with L.Ledger(read_only=True) as lg:
                it = lg.get(a[0]["id"])
            self.assertEqual((it["project"], it["env"], it["severity"], it["seen_count"]), ("etask", "prod", "S2", 2))
            self.assertEqual(D.import_outbox_if_writer().get("skipped"), None)


class RecoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rec-")
        mock.patch.dict(os.environ, {"WORK_DIR": self.tmp, "STEWARD_LEDGER": os.path.join(self.tmp, "l.db"),
                                     "STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid")}).start()
        res = [{"service": "svc", "last_hour": "x", "notes": [], "detections": [
            D._det("svc", "etask", "p95", "", "S2", "p95 tăng", "e")]}]
        self.iid = D.apply(res)[0]["id"]

    def tearDown(self):
        mock.patch.stopall()

    def notes(self):
        with L.Ledger(read_only=True) as lg:
            return [e["data"]["text"] for e in lg.events(self.iid) if e["op"] == "note"]

    def test_quiet_item_gets_one_close_proposal(self):
        quiet = [{"service": "svc", "last_hour": "x", "notes": [], "detections": []}]
        later = time.time() + 7 * 3600
        self.assertEqual(D.recovered(quiet, now=time.time() + 3600), [])            # 1 h: too early
        self.assertEqual([r["id"] for r in D.recovered(quiet, now=later)], [self.iid])
        self.assertEqual(D.recovered(quiet, now=later + 3600), [])                  # once
        self.assertTrue(self.notes()[0].startswith(D.RECOVER_TAG))

    def test_same_service_burst_proposes_unconfirmed_same_root(self):
        res = [{"service": "svc", "last_hour": "x", "notes": [], "detections": [
            D._det("svc", "etask", "path", "/api/x", "S3", "API chậm", "e"),
            D._det("svc", "etask", "log_spike", "error", "S3", "log", "e")]}]
        applied = D.apply(res)
        links = D.propose_roots(applied)
        self.assertEqual(len(links), 2)
        self.assertTrue(all(lk["a"] == self.iid and not lk["confirmed"] for lk in links))
        other = [{"service": "zzz", "last_hour": "x", "notes": [], "detections": [
            D._det("zzz", "etask", "p95", "", "S2", "p95", "e")]}]
        self.assertEqual(D.propose_roots(D.apply(other)), [])                     # another service
        self.assertEqual(D.propose_roots(D.apply(res)), [])                       # seen again: not new

    def test_blind_collector_or_still_firing_is_not_recovery(self):
        later = time.time() + 7 * 3600
        blind = [{"service": "svc", "last_hour": "x", "notes": [], "detections": [
            D._det("svc", "toolkit", "collector", "ingress", "S2", "mù", "e")]}]
        self.assertEqual(D.recovered(blind, now=later), [])
        firing = [{"service": "svc", "last_hour": "x", "notes": [], "detections": [
            D._det("svc", "etask", "p95", "", "S2", "p95 tăng", "e")]}]
        self.assertEqual(D.recovered(firing, now=later), [])


if __name__ == "__main__":
    unittest.main()
