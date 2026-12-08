#!/usr/bin/env python3
"""etask capacity: window compare by deploy (G0-M2) + absolute SLO rules in prod_detect (G0-M11)."""

import datetime as dt
import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
runpy.run_path(os.path.join(_ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.workflows.steward import capacity as C  # noqa: E402
from agent_skill_toolkit.workflows.steward import detect as D  # noqa: E402

VN = C.VN
H240 = "172.22.39.240"


def row(t, *, ok_frac=0.97, heavy_frac=0.99, image="0.1.0", busy=10.0, inuse=5, waits=0, reflag=2, not_running=0,
        oldest=0, lag=0, req=1000, prev=None):
    """One capacity row at datetime t. Counters accumulate from `prev` over the elapsed seconds."""
    d = (t - C.ts(prev)).total_seconds() if prev else 3600
    pt = prev["tablet"] if prev else {"Transactions": {"TotalTime": 0}, "FoundRowsPoolWaitCount": 0}
    pd = prev["db"][H240] if prev else {"Innodb_rows_read": 0, "Innodb_rows_inserted": 0, "Innodb_rows_updated": 0,
                                         "Innodb_rows_deleted": 0, "Innodb_row_lock_waits": 0, "Questions": 0}
    n_norm = int(req * 0.9)
    n_heavy = req - n_norm
    lt = int(n_norm * ok_frac)
    hv = int(n_heavy * heavy_frac)
    routes = {"POST /search-task": {"n": n_norm, "t": n_norm * 0.1, "e5": 0, "mx": 1,
                                    "b": {"lt_0_2": lt, "0_2_1": n_norm - lt}},
              "POST /search-project": {"n": n_heavy, "t": n_heavy * 0.6, "e5": 0, "mx": 3,
                                       "b": {"lt_0_2": 0, "0_2_1": hv, "1_3": n_heavy - hv}}}
    return {
        "taken_at": t.isoformat(),
        "api": {"from": (t - dt.timedelta(minutes=60)).isoformat(), "to": t.isoformat(), "requests": req,
                "time_sum_s": n_norm * 0.1 + n_heavy * 0.6, "5xx": 0, "p95": 0.5,
                "bands": {"lt_0_2": lt, "0_2_1": n_norm - lt + hv, "1_3": n_heavy - hv}, "routes": routes},
        "db": {H240: {"Innodb_rows_read": pd["Innodb_rows_read"] + int(50000 * d),
                      "Innodb_rows_inserted": pd["Innodb_rows_inserted"] + int(100 * d),
                      "Innodb_rows_updated": pd["Innodb_rows_updated"] + int(100 * d),
                      "Innodb_rows_deleted": pd["Innodb_rows_deleted"],
                      "Innodb_row_lock_waits": pd["Innodb_row_lock_waits"] + int(3 * d),
                      "Questions": pd["Questions"] + int(2000 * d)}},
        "tablet": {"Transactions": {"TotalTime": pt["Transactions"]["TotalTime"] + int(busy * d * 1e9)},
                   "FoundRowsPoolWaitCount": pt["FoundRowsPoolWaitCount"] + waits,
                   "FoundRowsPoolCapacity": 80, "FoundRowsPoolInUse": inuse},
        "reflag": {"streams": 60, "not_running": not_running, "max_s": reflag, "over_60s": int(reflag > 60),
                   "worst": [["-04", reflag]]},
        "outbox": {"by_status": {"PENDING": {"n": 3, "oldest_s": oldest}}},
        "kafka": {"etask-topic-task-init-request": {"group-task-init": {"lag": lag}}},
        "pods": {"image": image, "cpu_m_total": 1000},
    }


def series(start, hours, **kw):
    out, prev = [], None
    for i in range(hours):
        r = row(start + dt.timedelta(hours=i), prev=prev, **kw)
        out.append(r)
        prev = r
    return out


T0 = dt.datetime(2026, 12, 7, 8, 17, tzinfo=VN)          # Monday


class SloHelpersTest(unittest.TestCase):
    def test_heavy_classification_and_groups(self):
        self.assertTrue(C.is_heavy("POST /search-project"))
        self.assertTrue(C.is_heavy("POST /my-dashboard/org/summary"))
        self.assertFalse(C.is_heavy("POST /search-project-x"))
        self.assertFalse(C.is_heavy("GET /projects/home"))
        self.assertEqual(C.group_of("POST /v2/tasks"), "tasks")
        self.assertEqual(C.group_of("GET /tasks/{id}/timer"), "tasks")

    def test_slo_is_exact_at_band_edge(self):
        self.assertTrue(C.slo_ok("GET /a", 100, {"lt_0_2": 95, "0_2_1": 5}))
        self.assertFalse(C.slo_ok("GET /a", 100, {"lt_0_2": 94, "0_2_1": 6}))
        self.assertTrue(C.slo_ok("POST /search-project", 100, {"lt_0_2": 0, "0_2_1": 95, "1_3": 5}))
        self.assertFalse(C.slo_ok("POST /search-project", 100, {"0_2_1": 94, "ge_3": 6}))


class CompareTest(unittest.TestCase):
    def test_deploy_windows_and_aggregate(self):
        before = series(T0, 6, ok_frac=0.80, busy=30, image="0.1.0")
        after = [row(T0 + dt.timedelta(hours=6 + i), prev=(before[-1] if i == 0 else None), ok_frac=0.97,
                     busy=10, image="0.2.0") for i in range(1)]
        prev = after[0]
        for i in range(1, 6):
            prev = row(T0 + dt.timedelta(hours=6 + i), prev=prev, ok_frac=0.97, busy=10, image="0.2.0")
            after.append(prev)
        rows = before + after
        marks = C.deploy_marks(rows, [{"at": (T0 + dt.timedelta(hours=5, minutes=30)).isoformat(), "image": "0.2.0"}])
        self.assertEqual([i for _, i in marks], ["0.2.0"])          # first image has no change mark
        now = T0 + dt.timedelta(days=1)
        (b0, b1), (a0, a1) = C.deploy_windows(marks, "0.2.0", 3, now)
        self.assertEqual(b1, T0 + dt.timedelta(hours=5, minutes=30))
        self.assertEqual(a1, now)
        A = C.aggregate(C.select(rows, b0, b1))
        B = C.aggregate(C.select(rows, a0, a1))
        self.assertEqual(A["api"]["hours"], 6)
        self.assertEqual(B["api"]["hours"], 6)
        self.assertAlmostEqual(A["tx"]["busy_avg"], 30, places=3)
        self.assertAlmostEqual(B["tx"]["busy_avg"], 10, delta=0.5)   # the join pair is in no window
        self.assertEqual(A["api"]["normal"]["slo_ok"], 0)
        self.assertEqual(B["api"]["normal"]["slo_ok"], 1)
        self.assertAlmostEqual(B["db"][H240]["read"], 50000, delta=1)
        lines = dict((l[0], l) for l in C.compare_lines(A, B))
        self.assertEqual(lines["route THƯỜNG đạt SLO"][1:3], ("0/1", "1/1"))
        self.assertIn("điểm", lines["API <200 ms"][3])
        self.assertIn("slot tx etask_global TB (trần 80)", lines)
        text = C.render(C.compare_lines(A, B))
        self.assertIn("reference lag", text)

    def test_rollback_keeps_events_and_latest_occurrence_wins(self):
        dps = [{"at": "2026-12-01T00:00:00+07:00", "image": "A"}, {"at": "2026-12-02T00:00:00+07:00", "image": "B"},
               {"at": "2026-12-03T00:00:00+07:00", "image": "A"}]
        pods_rows = [row(dt.datetime(2026, 12, 2, 1, 17, tzinfo=VN), image="A"),
                     row(dt.datetime(2026, 12, 2, 2, 17, tzinfo=VN), image="B")]   # hourly sighting of B: later
        marks = C.deploy_marks(pods_rows, dps)
        self.assertEqual([i for _, i in marks], ["A", "B", "A"])
        now = dt.datetime(2026, 12, 9, tzinfo=VN)
        (b0, b1), (a0, a1) = C.deploy_windows(marks, "B", 7, now)
        self.assertEqual(a1, dt.datetime(2026, 12, 3, tzinfo=VN))      # after-window ends at the rollback
        (b0, b1), (a0, a1) = C.deploy_windows(marks, "A", 7, now)
        self.assertEqual(b0, dt.datetime(2026, 12, 2, tzinfo=VN))      # latest A: before = B's time

    def test_late_pod_sighting_after_rollback_invents_no_event(self):
        dps = [{"at": "2026-12-02T00:00:00+07:00", "image": "A"}, {"at": "2026-12-02T00:20:00+07:00", "image": "B"},
               {"at": "2026-12-02T00:40:00+07:00", "image": "A"}]
        rows = [row(dt.datetime(2026, 12, 1, 23, 17, tzinfo=VN), image="A"),
                row(dt.datetime(2026, 12, 2, 1, 17, tzinfo=VN), image="B"),     # stale view of B
                row(dt.datetime(2026, 12, 2, 2, 17, tzinfo=VN), image="A")]
        self.assertEqual([i for _, i in C.deploy_marks(rows, dps)], ["A", "B", "A"])
        # without deploys.jsonl the hourly sightings are the events
        self.assertEqual([i for _, i in C.deploy_marks(rows, [])], ["B", "A"])

    def test_partial_run_between_full_runs_keeps_counter_pairs(self):
        rows = series(T0, 2, busy=20)
        mid = {"taken_at": (T0 + dt.timedelta(minutes=30)).isoformat(), "api": rows[0]["api"]}
        rows.insert(1, mid)
        m = C.aggregate(rows)
        self.assertAlmostEqual(m["tx"]["busy_avg"], 20, places=3)
        self.assertAlmostEqual(m["db"][H240]["read"], 50000, delta=1)

    def test_manual_sample_does_not_displace_next_scheduled(self):
        rows = [row(T0), row(T0 + dt.timedelta(minutes=13)), row(T0 + dt.timedelta(hours=1))]
        self.assertEqual(C.aggregate(rows)["api"]["hours"], 2)

    def test_api_sample_straddling_boundary_is_excluded(self):
        rows = series(T0, 3)
        lo = C.ts(rows[0]) - dt.timedelta(minutes=30)                  # first sample started before lo
        self.assertEqual(C.aggregate(rows, lo=lo)["api"]["hours"], 2)
        self.assertEqual(C.aggregate(rows, hi=C.ts(rows[-1]) - dt.timedelta(minutes=1))["api"]["hours"], 2)

    def test_sample_ending_at_deploy_belongs_to_before(self):
        rows = series(T0, 4)
        t = C.ts(rows[2])                                              # deploy exactly at a sample time
        b = C.aggregate(C.select(rows, T0 - dt.timedelta(hours=2), t), lo=T0 - dt.timedelta(hours=2), hi=t)
        a = C.aggregate(C.select(rows, t, t + dt.timedelta(hours=3)), lo=t, hi=t + dt.timedelta(hours=3))
        self.assertEqual((b["api"]["hours"], a["api"]["hours"]), (3, 1))

    def test_scheduler_jitter_overlap_is_kept(self):
        rows = [row(T0 + dt.timedelta(minutes=1)), row(T0 + dt.timedelta(hours=1))]   # :18 then :17
        self.assertEqual(C.aggregate(rows)["api"]["hours"], 2)

    def test_zero_request_hour_counts_in_rate(self):
        rows = series(T0, 2)
        rows[1]["api"].update(requests=0, routes={}, bands={}, time_sum_s=0, p95=None)
        m = C.aggregate(rows)
        self.assertEqual(m["api"]["hours"], 2)
        self.assertAlmostEqual(m["api"]["req_s"], 1000 / 7200)

    def test_mysql_restart_pair_skipped_via_uptime(self):
        rows = series(T0, 3)
        for i, r in enumerate(rows):
            r["db"][H240]["Uptime"] = 10000 + i * 3600
        rows[2]["db"][H240]["Uptime"] = 5                              # restarted, counters still grew
        rows[2]["db"][H240]["Innodb_rows_read"] *= 10
        self.assertAlmostEqual(C.aggregate(rows)["db"][H240]["read"], 50000, delta=1)

    def test_unknown_deploy(self):
        with self.assertRaises(KeyError):
            C.deploy_windows([], "9.9.9", 3, T0)

    def test_overlapping_api_windows_counted_once_and_counter_reset_skipped(self):
        rows = series(T0, 3)
        dup = json.loads(json.dumps(rows[1]))
        dup["taken_at"] = (C.ts(rows[1]) + dt.timedelta(minutes=1)).isoformat()
        dup["api"]["from"] = (C.ts(rows[1]) - dt.timedelta(minutes=59)).isoformat()
        rows.insert(2, dup)
        rows[3]["tablet"]["Transactions"]["TotalTime"] = 0          # tablet restart
        m = C.aggregate(rows)
        self.assertEqual(m["api"]["hours"], 3)
        self.assertGreater(m["tx"]["busy_avg"], 0)

    def test_hours_filter_skips_weekend_and_night(self):
        sat = dt.datetime(2026, 12, 5, 10, 17, tzinfo=VN)
        rows = [row(sat), row(T0.replace(hour=3)), row(T0.replace(hour=10))]
        sel = C.select(rows, sat - dt.timedelta(days=1), T0 + dt.timedelta(days=1), (8, 17), True)
        self.assertEqual([r["taken_at"] for r in sel], [rows[2]["taken_at"]])

    def test_cli_compare_by_dates(self):
        tools = os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools")
        sys.path.insert(0, tools)
        import etask_capacity as E
        with tempfile.TemporaryDirectory() as d:
            rows = series(T0, 4) + series(T0 + dt.timedelta(days=1), 4, ok_frac=0.99)
            with open(os.path.join(d, "x.jsonl"), "w") as f:
                f.write("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
            old = E.OUT
            E.OUT = d
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = E.compare(SimpleNamespace(deploy=None, before="2026-12-07", after="2026-12-08:2026-12-08",
                                                   hours="8-17", all_hours=False, groups=5, json=False, days=3))
            finally:
                E.OUT = old
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("route THƯỜNG đạt SLO", out)
        self.assertNotIn("CẢNH BÁO", out)


class DetectCapacityTest(unittest.TestCase):
    NOW = T0 + dt.timedelta(hours=5, minutes=10)

    def check(self, rows):
        return D.check_capacity("etask-capacity", rows, [], now=self.NOW)

    def rules(self, res):
        return sorted((d["rule"], d["severity"]) for d in res["detections"])

    def test_quiet_when_within_slo(self):
        self.assertEqual(self.check(series(T0, 5))["detections"], [])

    def test_api_slo_normal_and_heavy(self):
        res = self.check(series(T0, 5, ok_frac=0.8, heavy_frac=0.5))
        self.assertEqual(self.rules(res), [("slo_api", "S3"), ("slo_api", "S3")])
        fps = sorted(d["fingerprint"] for d in res["detections"])
        self.assertEqual(fps, ["detect:etask-capacity:slo_api:heavy", "detect:etask-capacity:slo_api:normal"])
        self.assertTrue(all(d["project"] == "etask" for d in res["detections"]))

    def test_low_traffic_route_not_judged(self):
        self.assertEqual(self.check(series(T0, 5, ok_frac=0.5, req=40))["detections"], [])

    def test_route_judged_even_when_total_traffic_is_low(self):
        res = self.check(series(T0, 5, ok_frac=0.5, req=120))          # 108 req on one route, total < 200
        self.assertEqual(self.rules(res), [("slo_api", "S3")])

    def test_failed_latest_section_does_not_fall_back(self):
        rows = series(T0, 5, reflag=500, oldest=500)
        rows[-1]["reflag"] = {"error": "x"}
        del rows[-1]["outbox"]                                         # partial run without outbox
        rows[-2]["outbox"]["by_status"]["PENDING"]["oldest_s"] = 500
        res = self.check(rows)
        self.assertEqual(self.rules(res), [])
        self.assertTrue(res["blind"])
        self.assertIn("reflag", res["notes"][0])
        self.assertFalse(self.check(series(T0, 5))["blind"])

    def test_tx_threshold_is_absolute_40(self):
        rows = series(T0, 5, busy=50)
        for r in rows:
            r["tablet"]["FoundRowsPoolCapacity"] = 120
        self.assertEqual(self.rules(self.check(rows)), [("tx_slots", "S2")])

    def test_outbox_only_from_the_latest_scheduled_run(self):
        rows = series(T0, 5, oldest=90)
        rows.append({"taken_at": (T0 + dt.timedelta(hours=4, minutes=30)).isoformat(), "db": rows[-1]["db"]})
        res = D.check_capacity("etask-capacity", rows, [], now=T0 + dt.timedelta(hours=4, minutes=40))
        self.assertEqual(self.rules(res), [("outbox_age", "S2")])        # newest full run is 40 min old
        res = D.check_capacity("etask-capacity", rows, [], now=T0 + dt.timedelta(hours=5, minutes=40))
        self.assertEqual(self.rules(res), [])                            # 1 h 40 old: history, not live
        self.assertTrue(res["blind"])

    def test_partial_run_does_not_hide_stopped_timer(self):
        rows = series(T0, 5)
        late = T0 + dt.timedelta(hours=9)
        rows.append({"taken_at": late.isoformat(), "db": rows[-1]["db"]})   # manual `run --only db`
        res = D.check_capacity("etask-capacity", rows, [], now=late + dt.timedelta(minutes=10))
        self.assertIn(("stale", "S2"), self.rules(res))

    def test_tx_slots_reflag_outbox(self):
        res = self.check(series(T0, 5, busy=45, reflag=120, oldest=90))
        self.assertEqual(self.rules(res), [("outbox_age", "S2"), ("reflag", "S2"), ("tx_slots", "S2")])
        ev = {d["rule"]: d["evidence"] for d in res["detections"]}
        self.assertIn("TB 45.0 slot (ngưỡng 40", ev["tx_slots"])
        res = self.check(series(T0, 5, busy=39, reflag=700))
        self.assertEqual(self.rules(res), [("reflag", "S1")])
        self.assertEqual(self.rules(self.check(series(T0, 5, not_running=1))), [("reflag", "S2")])

    def test_old_rows_are_not_live_state(self):
        res = D.check_capacity("etask-capacity", series(T0, 5, busy=60, reflag=500),
                               [], now=T0 + dt.timedelta(hours=7))
        self.assertEqual(self.rules(res), [])                       # 3 h old: no live alarm, not yet stale
        res = D.check_capacity("etask-capacity", series(T0, 5), [], now=T0 + dt.timedelta(hours=9))
        self.assertEqual(self.rules(res), [("stale", "S2")])
        self.assertEqual(res["detections"][0]["project"], "toolkit")

    def test_collector_blind(self):
        rows = series(T0, 5)
        for r in rows[-3:]:
            r["reflag"] = {"error": "vtctld down"}
        self.assertEqual(self.rules(self.check(rows)), [("collector", "S2")])

    def test_run_routes_capacity_folder(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "etask-capacity"))
            with open(os.path.join(d, "etask-capacity", "2026-12-07.jsonl"), "w") as f:
                f.write("\n".join(json.dumps(r) for r in series(T0, 5, busy=50)))
            with mock.patch.dict(os.environ, {"PROD_DETECT_CAPACITY": "off"}):
                off = D.run(folder=d, now=self.NOW)
            with mock.patch.dict(os.environ, {"PROD_DETECT_CAPACITY": "on"}):
                res = D.run(folder=d, now=self.NOW)
        self.assertEqual(off[0]["detections"], [])
        self.assertIn("PROD_DETECT_CAPACITY", off[0]["notes"][0])
        self.assertEqual([r["service"] for r in res], ["etask-capacity"])
        self.assertEqual(self.rules(res[0]), [("tx_slots", "S2")])
        self.assertTrue(res[0]["last_hour"].startswith("2026-12-07 12:17"))


if __name__ == "__main__":
    unittest.main()
