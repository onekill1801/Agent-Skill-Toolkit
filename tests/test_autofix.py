"""MR autofix loop, increment 1 (mr-review/tools/autofix.py): the per-MR decision is a pure function of the
ledger, the job, the live MR and my FChat request — a loop starts only on MY request, advances only on a review
POSTED at the live head, never runs a 4th round, and treats any head move (human or bot) as "review this head"."""

import json
import os
import sys
import tempfile
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "mr-review", "tools"))

import autofix as A  # noqa: E402

H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
ME = "f-me"


def job(posted=(), requests=()):
    return {"id": "5-9", "project_id": 5, "iid": 9, "author": "me", "title": "t", "web_url": "u",
            "posted_rounds": list(posted), "requests": list(requests)}


def mr(head=H1, state="opened"):
    return {"state": state, "sha": head, "diff_refs": {"head_sha": head}}


def posted(head, at, round_=1):
    return {"status": "posted", "head_sha": head, "posted_at": at, "round": round_, "review_file": f"/r/{head}"}


def findings(blocking):
    return lambda entry: {"items": [{"id": "R1.1", "severity": "major"}] * blocking, "blocking": blocking, "error": ""}


class DecideTest(unittest.TestCase):
    def step(self, led, j, m, req, blocking=0, open_task=False, now=1000):
        return A.decide(led, j, m, req, open_task, findings_of=findings(blocking), now=now, max_n=3)

    def test_no_request_no_loop(self):
        led, act = self.step({}, job(), mr(), 0)
        self.assertEqual((led, act["do"]), ({}, "none"))

    def test_my_request_starts_loop_at_live_head(self):
        led, act = self.step({}, job(), mr(H1), 100)
        self.assertEqual(act["do"], "start")
        self.assertEqual((led["status"], led["waiting_head"], led["rounds_used"]), ("running", H1, 0))

    def test_request_on_closed_mr_does_not_start(self):
        led, act = self.step({}, job(), mr(H1, "merged"), 100)
        self.assertEqual((led, act["do"]), ({}, "none"))

    def test_review_posted_before_my_request_at_same_head_counts(self):
        # review_queue suppresses a re-review of the same head: waiting for a newer one would loop forever
        led, _ = self.step({}, job(), mr(H1), 100)
        _, act = self.step(led, job(posted=[posted(H1, 50)]), mr(H1), 100, blocking=1)
        self.assertEqual(act["do"], "start_round")

    def test_review_requests_are_bounded_per_head(self):
        led, _ = self.step({}, job(), mr(H1), 100)
        acts = []
        for t in (1000, 1030, 1700, 2400, 3100):          # coordinator ticks: 30 s apart, then 10+ min apart
            led, act = self.step(led, job(), mr(H1), 100, now=t)
            acts.append(act["do"])
        self.assertEqual(acts, ["enqueue_review", "wait_review", "enqueue_review", "needs_human", "none"])
        self.assertEqual(led["status"], "needs_human")

    def test_running_review_is_waited_for_not_counted(self):
        led, _ = self.step({}, job(), mr(H1), 100)
        for t in (1000, 5000, 9000):
            led, act = A.decide(led, job(), mr(H1), 100, False, findings_of=findings(0), now=t, max_n=3,
                                review_pending=True)
            self.assertEqual(act["do"], "wait_review")
        self.assertNotIn("review_requests", led)

    def test_clean_first_review_passes_without_rounds(self):
        led, _ = self.step({}, job(), mr(H1), 100)
        led, act = self.step(led, job(posted=[posted(H1, 200)]), mr(H1), 100, blocking=0)
        self.assertEqual((act["do"], act["rounds"], led["status"]), ("passed", 0, "passed"))

    def test_blocking_review_reserves_a_round_before_any_task(self):
        led, _ = self.step({}, job(), mr(H1), 100)
        led, act = self.step(led, job(posted=[posted(H1, 200)]), mr(H1), 100, blocking=2)
        self.assertEqual((act["do"], act["n"]), ("start_round", 1))
        self.assertEqual(led["rounds_used"], 1)
        self.assertEqual(led["rounds"][0]["reviewed_head"], H1)
        self.assertIn(led["loop_id"], led["rounds"][0]["task_ref"])

    def test_open_task_waits(self):
        led = {"status": "running", "waiting_head": H1, "request_at": 100, "rounds_used": 1, "rounds": [{}]}
        _, act = self.step(led, job(posted=[posted(H1, 200)]), mr(H1), 100, blocking=2, open_task=True)
        self.assertEqual(act["do"], "wait_task")

    def test_same_head_never_fixed_twice(self):
        # round 1 was reserved for H1; its task ended without a push (head unchanged) -> the review at H1 is
        # the SAME review: deciding again would start round 2 on identical input -> only a new head may advance
        led = {"status": "running", "loop_id": "L", "waiting_head": H1, "request_at": 100, "rounds_used": 1,
               "rounds": [{"n": 1, "reviewed_head": H1}]}
        led2, act = self.step(led, job(posted=[posted(H1, 200)]), mr(H1), 100, blocking=2)
        self.assertEqual(act["do"], "needs_human")
        self.assertEqual(led2["status"], "needs_human")

    def test_head_move_resets_wait_not_budget(self):
        led = {"status": "running", "loop_id": "L", "waiting_head": H1, "request_at": 100, "rounds_used": 2,
               "rounds": [{"n": 1, "reviewed_head": H1}, {"n": 2, "reviewed_head": H1}]}
        led2, act = self.step(led, job(), mr(H2), 100)
        self.assertEqual((act["do"], led2["waiting_head"], led2["rounds_used"]), ("moved", H2, 2))

    def test_third_round_then_stop(self):
        led = {"status": "running", "loop_id": "L", "waiting_head": H3, "request_at": 100, "rounds_used": 3,
               "rounds": [{"n": 3, "reviewed_head": H2}]}
        led2, act = self.step(led, job(posted=[posted(H3, 300, 4)]), mr(H3), 100, blocking=1)
        self.assertEqual((act["do"], led2["status"]), ("stopped", "stopped"))

    def test_fixed_after_rounds_passes(self):
        led = {"status": "running", "loop_id": "L", "waiting_head": H2, "request_at": 100, "rounds_used": 1,
               "rounds": [{"n": 1, "reviewed_head": H1}]}
        led2, act = self.step(led, job(posted=[posted(H1, 200), posted(H2, 300, 2)]), mr(H2), 100, blocking=0)
        self.assertEqual((act["do"], act["rounds"], led2["status"]), ("passed", 1, "passed"))

    def test_mr_closed_cancels(self):
        led = {"status": "running", "waiting_head": H1, "request_at": 100, "rounds_used": 1}
        led2, act = self.step(led, job(), mr(H1, "closed"), 100)
        self.assertEqual((act["do"], led2["status"]), ("cancel", "cancelled"))

    def test_new_request_restarts_closed_loop(self):
        led = {"status": "stopped", "loop_id": "OLD", "request_at": 100, "rounds_used": 3}
        led2, act = self.step(led, job(), mr(H2), 500)
        self.assertEqual(act["do"], "start")
        self.assertNotEqual(led2["loop_id"], "OLD")
        self.assertEqual(led2["rounds_used"], 0)

    def test_new_request_while_running_keeps_loop(self):
        led = {"status": "running", "loop_id": "L", "waiting_head": H1, "request_at": 100, "rounds_used": 2,
               "rounds": []}
        led2, _ = self.step(led, job(), mr(H1), 500)
        self.assertEqual((led2["loop_id"], led2["rounds_used"], led2["request_at"]), ("L", 2, 500))

    def test_archive_problems_are_errors(self):
        self.assertTrue(A.open_findings({"archive_failed": True, "review_file": "/x"})["error"])

    def test_missing_history_needs_human(self):
        led = {"status": "running", "waiting_head": H1, "request_at": 100, "rounds_used": 0, "rounds": []}
        led2, act = A.decide(led, job(posted=[posted(H1, 200)]), mr(H1), 100, False,
                             findings_of=lambda e: {"items": [], "blocking": 0, "error": "gone"}, now=1, max_n=3)
        self.assertEqual((act["do"], led2["status"]), ("needs_human", "needs_human"))


class RequestTest(unittest.TestCase):
    def test_only_my_fchat_requests(self):
        j = job(requests=[{"source": "fchat", "by_id": "other", "at": 900},
                          {"source": "mr_watch", "by_id": ME, "at": 800},
                          {"source": "fchat", "by_id": ME, "at": 300},
                          {"source": "fchat", "by_id": ME, "at": 400}])
        self.assertEqual(A.my_request_at(j, ME), 400)
        self.assertEqual(A.my_request_at(job(), ME), 0)


class OpenFindingsTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def write(self, name, data):
        p = os.path.join(self.d, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return p

    def test_new_and_carried(self):
        prev = self.write("p.json", {"open": [{"id": "R1.1", "severity": "blocker", "title": "NPE"},
                                              {"id": "R1.2", "severity": "minor", "title": "tên"}]})
        rev = self.write("r.json", {"findings": [{"severity": "major", "title": "race"},
                                                 {"severity": "nit", "title": "dấu cách"}],
                                    "previous_findings": [{"id": "R1.1", "status": "not_fixed"},
                                                          {"id": "R1.2", "status": "fixed"}]})
        out = A.open_findings({"round": 2, "review_file": rev, "prev_file": prev})
        self.assertEqual(out["error"], "")
        self.assertEqual([(i["id"], i["severity"]) for i in out["items"]],
                         [("R2.1", "major"), ("R2.2", "nit"), ("R1.1", "blocker")])
        self.assertEqual(out["blocking"], 2)

    def test_carried_without_history_is_an_error(self):
        rev = self.write("r.json", {"findings": [], "previous_findings": [{"id": "R1.1", "status": "disputed"}]})
        self.assertTrue(A.open_findings({"round": 2, "review_file": rev, "prev_file": "/nope"})["error"])
        prev = self.write("p.json", {"open": [{"id": "R1.1", "severity": "major", "history_gap": True}]})
        self.assertTrue(A.open_findings({"round": 2, "review_file": rev, "prev_file": prev})["error"])

    def test_missing_review_file(self):
        self.assertTrue(A.open_findings({"review_file": "/nope"})["error"])


if __name__ == "__main__":
    unittest.main()
