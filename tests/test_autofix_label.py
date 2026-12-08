"""MR autofix loop — label trigger + machine pin (mr-review/tools/autofix.py):
- a loop starts on MY MR when I add MR_AUTOFIX_LABEL (the latest 'add' event is the request time);
- only the MR_AUTOFIX_MACHINE machine ticks (.env is synced between machines), and that machine keeps
  claiming mr_autofix + review_mr even when the runner schedule picked another machine."""

import contextlib
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "mr-review", "tools"))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "_runtime"))

import autofix as A  # noqa: E402
from agent_skill_toolkit.workflows.steward import runner as R  # noqa: E402

H1 = "1" * 40


def ev(action, name, at):
    return {"action": action, "label": {"name": name}, "created_at": at}


class LabelAddedAtTest(unittest.TestCase):
    def test_latest_add_of_that_label(self):
        events = [ev("add", "autofix", "2026-12-08T01:00:00Z"), ev("remove", "autofix", "2026-12-08T02:00:00Z"),
                  ev("add", "autofix", "2026-12-08T03:00:00.000Z"), ev("add", "other", "2026-12-09T00:00:00Z")]
        self.assertEqual(A.label_added_at(events, "autofix"), 1796698800)   # 2026-12-08T03:00:00Z

    def test_never_added(self):
        self.assertEqual(A.label_added_at([ev("add", "x", "2026-12-08T01:00:00Z")], "autofix"), 0)
        self.assertEqual(A.label_added_at(None, "autofix"), 0)
        self.assertEqual(A.label_added_at([{"action": "add", "label": {"name": "autofix"},
                                            "created_at": "garbage"}], "autofix"), 0)


class LabelRequestsTest(unittest.TestCase):
    """GitLab reads: every page of both endpoints; any error keeps the cached answer."""

    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self.calls = []
        p = [mock.patch.object(A.rc, "temp_dir", lambda *parts: os.path.join(self.d, parts[-1])),
             mock.patch.object(A, "label", lambda: "autofix"),
             mock.patch.object(A.rc, "cfg_int", lambda k, d: d)]
        for x in p:
            x.start()
            self.addCleanup(x.stop)
        import gitlab_api
        self.gl = gitlab_api
        base = mock.patch.object(gitlab_api.config, "gitlab_base_url", lambda: "https://g/api/v4")
        base.start()
        self.addCleanup(base.stop)

    def fake(self, mrs, events_for, fail=None):
        def req(url):
            self.calls.append(url)
            if fail and fail(url):
                raise OSError("network down")
            page = int(url.rsplit("page=", 1)[1])
            if "/resource_label_events" in url:
                iid = int(url.split("/merge_requests/")[1].split("/")[0])
                allv = events_for(iid)
            else:
                allv = mrs
            return allv[(page - 1) * 100: page * 100]
        return mock.patch.object(self.gl, "_request", req)

    def test_reads_every_page(self):
        mrs = [{"project_id": 5, "iid": i} for i in range(1, 151)]          # 2 pages of MRs
        def events(iid):                                                     # MR 150: label added on page 2
            evs = [ev("add", "other", "2026-12-08T01:00:00Z")] * 120
            if iid == 150:
                evs.append(ev("add", "autofix", "2026-12-08T03:00:00Z"))
            return evs
        with self.fake(mrs, events):
            got = A.label_requests(now=10_000)
        self.assertEqual(got, {(5, 150): 1796698800})

    def test_network_error_keeps_cache_and_waits_the_interval(self):
        with self.fake([{"project_id": 5, "iid": 9}], lambda iid: [ev("add", "autofix", "2026-12-08T03:00:00Z")]):
            self.assertEqual(A.label_requests(now=10_000), {(5, 9): 1796698800})
        with self.fake([], lambda iid: [], fail=lambda url: True):
            self.assertEqual(A.label_requests(now=10_400), {(5, 9): 1796698800})   # error: cache kept
        n = len(self.calls)
        with self.fake([], lambda iid: [], fail=lambda url: True):
            A.label_requests(now=10_500)                                       # inside the interval: no call
        self.assertEqual(len(self.calls), n)

    def test_events_endpoint_error_keeps_cache(self):
        with self.fake([{"project_id": 5, "iid": 9}], lambda iid: [ev("add", "autofix", "2026-12-08T03:00:00Z")]):
            A.label_requests(now=10_000)
        with self.fake([{"project_id": 5, "iid": 9}], lambda iid: [],
                       fail=lambda url: "resource_label_events" in url):
            self.assertEqual(A.label_requests(now=10_400), {(5, 9): 1796698800})


class ConfigTest(unittest.TestCase):
    def cfg(self, **kv):
        return mock.patch.object(A.rc.config, "get", lambda k, d=None: kv.get(k, d))

    def test_label_default_and_off(self):
        with self.cfg():
            self.assertEqual(A.label(), "autofix")
        with self.cfg(MR_AUTOFIX_LABEL="off"):
            self.assertEqual(A.label(), "")

    def test_machine_pin(self):
        with self.cfg(MR_AUTOFIX_MACHINE=""):
            self.assertEqual(A.machine_ok(), (True, ""))
        with self.cfg(MR_AUTOFIX_MACHINE="ubuntu-c"), mock.patch.object(R, "my_alias", lambda: "ubuntu-c"):
            self.assertTrue(A.machine_ok()[0])
        with self.cfg(MR_AUTOFIX_MACHINE="ubuntu-c"), mock.patch.object(R, "my_alias", lambda: "windows"):
            ok, why = A.machine_ok()
            self.assertFalse(ok)
            self.assertIn("windows", why)

    def test_pinned_kinds_only_on_the_pinned_machine_when_on(self):
        with self.cfg(MR_AUTOFIX="on", MR_AUTOFIX_MACHINE="ubuntu-c"), mock.patch.object(R, "my_alias", lambda: "ubuntu-c"):
            self.assertEqual(A.pinned_kinds(), ("mr_autofix", "review_mr@autofix"))
        with self.cfg(MR_AUTOFIX="on", MR_AUTOFIX_MACHINE="ubuntu-c"), mock.patch.object(R, "my_alias", lambda: "windows"):
            self.assertEqual(A.pinned_kinds(), ())
        with self.cfg(MR_AUTOFIX="shadow", MR_AUTOFIX_MACHINE="ubuntu-c"), mock.patch.object(R, "my_alias", lambda: "ubuntu-c"):
            self.assertEqual(A.pinned_kinds(), ())
        with self.cfg(MR_AUTOFIX="on"):
            self.assertEqual(A.pinned_kinds(), ())    # not pinned: the runner hold decides as before


class FakeStore:
    def __init__(self):
        self.hold = "unset"

    def set_runner_hold(self, kinds, why=""):
        self.hold = list(kinds)

    def clear_runner_hold(self):
        self.hold = None


class ApplyHoldTest(unittest.TestCase):
    def test_extra_kinds_added_when_not_runner(self):
        st = FakeStore()
        R.apply_hold(st, {"runner": False, "draining": False, "why": "x"}, extra_kinds=("mr_autofix", "review_mr"))
        self.assertEqual(st.hold, ["mr_autofix", "review_mr"])

    def test_draining_keeps_drain_kinds(self):
        st = FakeStore()
        R.apply_hold(st, {"runner": False, "draining": True, "why": "x"}, extra_kinds=("mr_autofix",))
        self.assertEqual(st.hold, list(R.DRAIN_KINDS) + ["mr_autofix"])

    def test_runner_has_no_hold_and_default_unchanged(self):
        st = FakeStore()
        R.apply_hold(st, {"runner": True, "draining": False, "why": ""}, extra_kinds=("mr_autofix",))
        self.assertIsNone(st.hold)
        st = FakeStore()
        R.apply_hold(st, {"runner": False, "draining": False, "why": "x"})
        self.assertEqual(st.hold, [])


class TickTest(unittest.TestCase):
    """shadow mode: decisions only (no store); ledgers kept in memory."""

    def setUp(self):
        self.ledgers, self.enqueued = {}, []
        self.jobs = []
        self.labelled = {}
        p = [
            mock.patch.object(A, "mode", lambda: "shadow"),
            mock.patch.object(A, "machine_ok", lambda: (True, "")),
            mock.patch.object(A, "my_gitlab_username", lambda: "me"),
            mock.patch.object(A, "my_fchat_id", mock.Mock(side_effect=RuntimeError("no fchat"))),
            mock.patch.object(A, "enabled_since", lambda: 100),
            mock.patch.object(A, "label_requests", lambda: self.labelled),
            mock.patch.object(A, "load_ledger", lambda pid, iid: dict(self.ledgers.get((pid, iid), {}))),
            mock.patch.object(A, "save_ledger", lambda pid, iid, led: self.ledgers.__setitem__((pid, iid), led) or led),
            mock.patch.object(A, "ledger_lock", lambda pid, iid: contextlib.nullcontext()),
            mock.patch.object(A, "_log_shadow", lambda rec: None),
            mock.patch.object(A.rc, "all_jobs", lambda: list(self.jobs)),
            mock.patch.object(A.rc, "gitlab_mr", lambda pid, iid: {"state": "opened", "sha": H1,
                                                                   "diff_refs": {"head_sha": H1}}),
        ]
        for x in p:
            x.start()
            self.addCleanup(x.stop)

    def job(self, author="me"):
        return {"id": "5-9", "project_id": 5, "iid": 9, "author": author, "status": "done",
                "posted_rounds": [], "requests": []}

    def test_label_starts_a_loop_without_fchat(self):
        self.jobs = [self.job()]
        self.labelled = {(5, 9): 500}
        out = A.tick()
        self.assertEqual([a.get("do") for a in out["actions"]], ["start"])
        self.assertEqual(self.ledgers[(5, 9)]["request_at"], 500)

    def test_label_before_since_or_on_someone_elses_mr_is_ignored(self):
        self.jobs = [self.job()]
        self.labelled = {(5, 9): 50}
        self.assertEqual(A.tick()["actions"], [])
        self.jobs = [self.job(author="other")]
        self.labelled = {(5, 9): 500}
        self.assertEqual(A.tick()["actions"], [])

    def test_closed_loop_does_not_restart_on_the_same_label(self):
        self.jobs = [self.job()]
        self.labelled = {(5, 9): 500}
        self.ledgers[(5, 9)] = {"status": "passed", "request_at": 500}
        self.assertEqual(A.tick()["actions"], [])
        self.labelled = {(5, 9): 900}                       # removed + re-added: new loop
        self.assertEqual([a.get("do") for a in A.tick()["actions"]], ["start"])

    def test_labelled_mr_without_job_is_not_enqueued_in_shadow(self):
        self.labelled = {(5, 9): 500}
        self.assertEqual(A.tick()["actions"], [])

    def test_other_machine_does_nothing(self):
        with mock.patch.object(A, "machine_ok", lambda: (False, "pinned elsewhere")):
            self.jobs = [self.job()]
            self.labelled = {(5, 9): 500}
            out = A.tick()
        self.assertEqual((out["actions"], out["skipped"]), ([], "pinned elsewhere"))


class HoldSourceClaimTest(unittest.TestCase):
    """store.claim with a "kind@source" hold: only that source's tasks of that kind are claimable."""

    def test_only_autofix_reviews_are_claimed(self):
        import tempfile
        from agent_skill_toolkit.core import store as S
        from agent_skill_toolkit.workflows.intake import gate
        d = tempfile.mkdtemp()
        with S.Store(os.path.join(d, "t.db")) as st:
            old = gate.submit(st, "mr_watch", "review_mr", "5765-135", title="old")
            mine = gate.submit(st, "autofix", "review_mr", "5401-1", title="mine")
            fix = st.add("mr_autofix", "autofix:5401-1:x:1", title="r1")
            st.set_runner_hold(["mr_autofix", "review_mr@autofix"], "windows runs")
            got = []
            for _ in range(4):
                c = st.claim("me", lease_s=60)
                if not c:
                    break
                got.append(c["id"])
            self.assertEqual(sorted(got), sorted([mine["id"], fix["id"]]))
            self.assertNotIn(old["id"], got)
            st.set_runner_hold([], "nothing")
            self.assertEqual(st.claim("me", lease_s=60), {})


class ReviewClaimableTest(unittest.TestCase):
    """A review the pinned machine cannot claim (another source, runner hold) is not 'pending'."""

    def store(self):
        import tempfile
        from agent_skill_toolkit.core import store as S
        return S.Store(os.path.join(tempfile.mkdtemp(), "t.db"))

    def test_foreign_review_under_hold_is_not_pending(self):
        from agent_skill_toolkit.workflows.intake import gate
        with self.store() as st:
            gate.submit(st, "mr_watch", "review_mr", "5-9", title="old")
            job = {"id": "5-9"}
            self.assertTrue(A.review_claimable(st, job))                    # no hold: the runner runs it
            st.set_runner_hold(["mr_autofix", "review_mr@autofix"], "windows")
            self.assertFalse(A.review_claimable(st, job))
            gate.submit(st, "autofix", "review_mr", "5-10", title="mine")
            self.assertTrue(A.review_claimable(st, {"id": "5-10"}))
            self.assertTrue(A.review_claimable(st, {"id": "5-11"}))         # no task at all
            self.assertTrue(A.review_claimable(None, job))                  # shadow: no store

    def test_enqueue_takes_over_a_foreign_open_review(self):
        from agent_skill_toolkit.workflows.intake import gate
        with self.store() as st:
            old = gate.submit(st, "mr_watch", "review_mr", "5-9", title="old")
            st.set_runner_hold(["mr_autofix", "review_mr@autofix"], "windows")
            self.assertEqual(st.claim("me", lease_s=60), {})                 # not claimable as it is

            def enqueue(pid, iid, **kw):                                     # review_flow dedups on (kind, ref)
                t = gate.submit(st, kw["source"], "review_mr", f"{pid}-{iid}", title="again")
                return {"task_id": t["id"], "task_duplicate": t["duplicate"]}
            import review_flow
            with mock.patch.object(review_flow, "enqueue", enqueue):
                out = A.execute(st, {}, {"project_id": 5, "iid": 9, "id": "5-9"}, {"do": "enqueue_review"})
            self.assertEqual((out["review_task"], out["taken_over"]), (old["id"], True))
            self.assertEqual(st.get(old["id"])["data"]["intake"]["taken_over_from"], "mr_watch")
            self.assertEqual(st.claim("me", lease_s=60)["id"], old["id"])    # now the pinned machine runs it
            self.assertFalse(st.retag_source(old["id"], "autofix"))          # idempotent

    def test_blocked_review_is_never_pending_nor_taken_over(self):
        from agent_skill_toolkit.workflows.intake import gate
        with self.store() as st:
            old = gate.submit(st, "mr_watch", "review_mr", "5-9", title="waits for approval")
            st.db.execute("update tasks set status='blocked' where id=?", (old["id"],))
            st.set_runner_hold(["mr_autofix", "review_mr@autofix"], "windows")
            self.assertFalse(A.review_claimable(st, {"id": "5-9"}))

            def enqueue(pid, iid, **kw):
                t = gate.submit(st, kw["source"], "review_mr", f"{pid}-{iid}", title="again")
                return {"task_id": t["id"], "task_duplicate": t["duplicate"]}
            import review_flow
            with mock.patch.object(review_flow, "enqueue", enqueue):
                out = A.execute(st, {}, {"project_id": 5, "iid": 9, "id": "5-9"}, {"do": "enqueue_review"})
            self.assertNotIn("taken_over", out)
            self.assertEqual(st.get(old["id"])["data"]["intake"]["source"], "mr_watch")
            self.assertFalse(A.review_claimable(st, {"id": "5-9"}))     # still not pending: bounded -> needs_human

    def test_tick_asks_its_own_review_instead_of_waiting(self):
        decided = {}

        def fake_decide(led, job, mr, req, open_task, **kw):
            decided["pending"] = kw.get("review_pending")
            return led, {"do": "none"}
        with mock.patch.object(A, "mode", lambda: "shadow"), mock.patch.object(A, "machine_ok", lambda: (True, "")), \
                mock.patch.object(A, "my_gitlab_username", lambda: "me"), \
                mock.patch.object(A, "my_fchat_id", mock.Mock(side_effect=TimeoutError("fchat hung"))), \
                mock.patch.object(A, "enabled_since", lambda: 100), \
                mock.patch.object(A, "label_requests", lambda: {(5, 9): 500}), \
                mock.patch.object(A, "load_ledger", lambda pid, iid: {}), \
                mock.patch.object(A, "ledger_lock", lambda pid, iid: contextlib.nullcontext()), \
                mock.patch.object(A, "review_claimable", lambda st, job: False), \
                mock.patch.object(A, "decide", fake_decide), \
                mock.patch.object(A.rc, "all_jobs", lambda: [{"id": "5-9", "project_id": 5, "iid": 9, "author": "me",
                                                              "status": "queued", "requests": []}]), \
                mock.patch.object(A.rc, "gitlab_mr", lambda pid, iid: {"state": "opened", "sha": H1}):
            A.tick()                                     # FChat lookup timing out does not stop the tick
        self.assertIs(decided["pending"], False)


if __name__ == "__main__":
    unittest.main()
