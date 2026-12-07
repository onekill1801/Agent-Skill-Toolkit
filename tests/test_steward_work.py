#!/usr/bin/env python3
"""S2 steward dev slice: [Làm] -> analyse -> code -> push -> Draft MR -> review -> §6 shadow (repo-steward §16).
Real git (a local bare origin), fake agent / GitLab / review queue, notifications to a file."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
runpy.run_path(os.path.join(_ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools"))
from agent_skill_toolkit.core import human  # noqa: E402
from agent_skill_toolkit.core import store as S  # noqa: E402
from agent_skill_toolkit.workflows import engine as E  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import work as W  # noqa: E402


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class PureTest(unittest.TestCase):
    def test_branch_and_slug(self):
        it = {"id": "etask#I-ab3cd", "kind": "issue", "title": "Lỗi đường dẫn /org/workload chậm 14 s"}
        self.assertEqual(W.branch_name(it), "fix/steward-i-ab3cd-loi-duong-dan-org-workload-cham-14-s")
        self.assertTrue(W.branch_name({**it, "kind": "feature"}).startswith("feat/"))

    def test_human_planned_only(self):
        ev = [{"op": "status", "by": "human:dashboard", "data": {"to": "planned"}}]
        self.assertTrue(W.human_planned({"status": "planned"}, ev))
        self.assertFalse(W.human_planned({"status": "planned"}, ev + [
            {"op": "status", "by": "agent:x", "data": {"to": "planned"}}]))
        self.assertFalse(W.human_planned({"status": "planned"},
                                         [{"op": "status", "by": "unverified:human:x", "data": {"to": "planned"}}]))
        self.assertFalse(W.human_planned({"status": "new"}, ev))

    def test_parse_analysis(self):
        a = W.parse_analysis('bla {"x": 1} prose\n```json\n{"fixable": true, "root_cause": "A.java:3", '
                             '"plan": ["đổi"], "risk": "weird"}\n```')
        self.assertTrue(a["fixable"])
        self.assertEqual(a["risk"], "medium")
        self.assertFalse(W.parse_analysis("no json")["fixable"])
        self.assertFalse(W.parse_analysis('{"fixable": true, "plan": []}')["fixable"])
        env = json.dumps({"result": 'ok {"fixable": false, "not_fixable_reason": "infra"}'})
        self.assertEqual(W.parse_analysis(env)["not_fixable_reason"], "infra")

    def test_shadow_rules(self):
        ok = {"target": "develop", "default_target": "develop", "draft": False, "verify": "passed",
              "review": {"status": "posted", "head_sha": "h", "blockers": 0}, "head_sha": "h",
              "protected": [], "merge_method": "ff", "commits_ours": True, "unresolved": 0}
        self.assertEqual(W.shadow(ok), {"would_merge": True, "reasons": []})
        bad = W.shadow({**ok, "verify": "none", "merge_method": "merge", "draft": True,
                        "protected": ["src/main/resources/config/liquibase/x.xml"],
                        "review": {"status": "posted", "head_sha": "old"}})
        self.assertFalse(bad["would_merge"])
        txt = " ".join(bad["reasons"])
        for frag in ("§6.4", "§6.3", "Draft", "§6.7", "đúng head"):
            self.assertIn(frag, txt)

    def test_protected(self):
        self.assertEqual(W.protected_hits("etask", ["a/B.java", "src/main/resources/config/liquibase/c.xml",
                                                    ".gitlab-ci.yml"]),
                         [".gitlab-ci.yml", "src/main/resources/config/liquibase/c.xml"])
        self.assertEqual(W.protected_hits("other", ["src/main/resources/config/liquibase/c.xml"]), [])

    def test_texts_escape(self):
        t = W.detection_text({"id": "p#I-1", "severity": "S1", "project": "p", "title": "<b>x</b>"}, "created", "e&")
        self.assertIn("&lt;b&gt;", t)
        self.assertIn("e&amp;", t)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="stw-")
        self.work = os.path.join(self.tmp, "work")
        self.notes = os.path.join(self.tmp, "notify.jsonl")
        mock.patch.dict(os.environ, {
            "WORK_DIR": self.work, "TOOLKIT_STATE_DIR": self.tmp, "TOOLKIT_STORE": os.path.join(self.tmp, "t.db"),
            "STEWARD_LEDGER": os.path.join(self.work, "steward", "ledger.db"),
            "STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid"), "STEWARD_NOTIFY": "file:" + self.notes,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@x"}).start()
        os.makedirs(os.path.join(self.work, "steward"), exist_ok=True)

    def tearDown(self):
        mock.patch.stopall()

    def sent(self):
        try:
            with open(self.notes, encoding="utf-8") as f:
                return [json.loads(x) for x in f]
        except OSError:
            return []


class NotifyTest(Base):
    def test_send_dedupes_and_off(self):
        import steward_notify as N
        self.assertTrue(N.send("a", key="k")["sent"])
        self.assertEqual(N.send("a", key="k")["why"], "already sent")
        self.assertTrue(N.send("b")["sent"])                     # no key: always
        with mock.patch.dict(os.environ, {"STEWARD_NOTIFY": "off"}):
            self.assertFalse(N.send("c", key="z")["sent"])
        self.assertEqual(len(self.sent()), 2)

    def test_detections_only_new_s1_s2(self):
        import steward_notify as N
        res = [{"detections": [
            {"fingerprint": "detect:a:5xx", "severity": "S1", "project": "etask", "title": "5xx", "evidence": "8 %"},
            {"fingerprint": "detect:a:path:/x", "severity": "S3", "project": "etask", "title": "slow"},
            {"fingerprint": "detect:a:p95", "severity": "S2", "project": "etask", "title": "p95"}]}]
        items = [{"id": "etask#I-1", "fingerprint": "detect:a:5xx", "created": True},
                 {"id": "etask#I-2", "fingerprint": "detect:a:path:/x", "created": True},
                 {"id": "etask#I-3", "fingerprint": "detect:a:p95", "created": False, "reopened": False}]
        out = N.notify_detections(res, items)
        self.assertEqual([o["id"] for o in out], ["etask#I-1"])
        N.notify_detections(res, items)                           # same again: not re-sent
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("5xx", self.sent()[0]["text"])

    def test_digest(self):
        import steward_notify as N
        with L.Ledger() as lg:
            lg.apply(L.new_op("add", "agent", project="etask", title="hot", severity="S1"))
        self.assertIn("S1/S2 1", N.digest_text())


class LearnTest(Base):
    def test_human_corrections_become_feedback_once(self):
        from agent_skill_toolkit.workflows.steward import learn
        with L.Ledger() as lg:
            a = lg.apply(L.new_op("add", "agent:prod_detect", project="etask", title="p95 tăng", source="detect",
                                  fingerprint="detect:svc:p95", severity="S2"))["id"]
            b = lg.apply(L.new_op("add", "agent:prod_detect", project="etask", title="log lạ", source="detect",
                                  fingerprint="detect:svc:log_new:x", severity="S2"))["id"]
            m = lg.apply(L.new_op("add", "human:cli", project="etask", title="tự ghi", source="cli"))["id"]
            with human.web_decision("human:dashboard"):
                lg.apply(L.new_op("status", "human:dashboard", item_id=a, to="closed", reason="tải cao", code="not_a_bug"))
                lg.apply(L.new_op("severity", "human:dashboard", item_id=b, severity="S4", reason="ồn"))
                lg.apply(L.new_op("status", "human:dashboard", item_id=m, to="closed", reason="x", code="not_a_bug"))
            lg.apply(L.new_op("status", "agent:x", item_id=b, to="needs_human", reason="agent"))
        r1 = learn.harvest()
        self.assertEqual(r1["records"], 2)                        # own item closed by a human: not a correction
        self.assertEqual(learn.harvest()["records"], 0)            # cursor + uuid: never twice
        with open(learn.feedback_path("etask"), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual({(r["stage"], r["human_action"]) for r in rows}, {("detect", "rejected"), ("triage", "overridden")})
        self.assertIn("p95", learn.recall("etask", "etask-stats p95 tăng"))
        with human.web_decision("human:dashboard"):
            L.submit(L.new_op("status", "human:dashboard", item_id=b, to="planned", reason="thử lại"))
        self.assertEqual(learn.harvest()["records"], 1)            # retry after needs_human
        self.assertIn("Past corrections", W.analyze_prompt({"id": "x#1", "project": "etask", "title": "p95"}, [],
                                                           "develop", learn.recall("etask", "p95")))


class FakeGitLab:
    def __init__(self):
        self.mrs, self.created = [], []

    def project_scope(self, pid):
        import contextlib
        return contextlib.nullcontext()

    token_scope = project_scope

    def open_mrs_from(self, branch):
        return [m for m in self.mrs if m["source_branch"] == branch]

    def create_merge_request(self, src, title, target, desc):
        n = 7 + len(self.created)
        m = {"iid": n, "web_url": f"https://gl/x/-/merge_requests/{n}", "source_branch": src, "target_branch": target,
             "title": title, "description": desc, "draft": title.startswith("Draft:"), "sha": None}
        self.mrs.append(m)
        self.created.append(m)
        return m

    def get_merge_request(self, iid):
        return next((m for m in self.mrs if m["iid"] == iid), self.mrs[0])

    def project_info(self):
        return {"merge_method": "merge"}

    def get_mr_discussions(self, iid):
        return []


class FlowTest(Base):
    def setUp(self):
        super().setUp()
        origin = os.path.join(self.tmp, "origin.git")
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "develop", origin)
        clone = os.path.join(self.work, "gitlab", "g", "repo")
        sh(self.tmp, "git", "clone", "-q", origin, clone)
        sh(clone, "git", "checkout", "-q", "-b", "develop")
        with open(os.path.join(clone, "A.java"), "w") as f:
            f.write("class A {}\n")
        sh(clone, "git", "add", "-A")
        sh(clone, "git", "commit", "-q", "-m", "init")
        sh(clone, "git", "push", "-q", "origin", "develop")
        self.origin, self.clone = origin, clone
        with open(os.path.join(self.work, "projects.json"), "w") as f:
            json.dump({"repo": {"clone_dir": "work:gitlab/g/repo", "gitlab_project_id": 99,
                                "default_branch": "develop"}}, f)
        with L.Ledger() as lg:
            self.iid = lg.apply(L.new_op("add", "agent", project="repo", title="NPE ở A", severity="S2",
                                         env="prod", evidence="stack A.java:1"))["id"]
        import steward
        self.ST = steward
        self.gl = FakeGitLab()
        self.turns = []
        rf = types.ModuleType("review_flow")
        rf.enqueue = lambda project, iid, **kw: {"job_id": "99-7", "task_id": "rt1"}
        mock.patch.dict(sys.modules, {"review_flow": rf}).start()
        mock.patch.object(steward, "gl", lambda: self.gl).start()
        mock.patch.object(steward, "gitlab_token", lambda: "").start()
        mock.patch.object(steward, "agent", self.fake_agent).start()

    def fake_agent(self, ctx, prompt, cwd, read_only, timeout):
        self.turns.append(("ro" if read_only else "rw", prompt))
        if read_only:
            return 'phân tích\n{"fixable": %s, "root_cause": "A.java:1 null", "plan": ["thêm kiểm null"], ' \
                   '"files": ["A.java"], "tests": ["ATest"], "risk": "low", "not_fixable_reason": "hạ tầng"}' \
                   % ("true" if self.fixable else "false")
        with open(os.path.join(cwd, "A.java"), "w") as f:
            f.write("class A { /* null-safe */ }\n")
        return '{"done": true, "summary": "kiểm null", "tests_run": ["ATest"], "tests_passed": true}'

    fixable = True

    def plan(self, by_human=True):
        if by_human:
            with human.web_decision("human:dashboard"):
                L.submit(L.new_op("status", "human:dashboard", item_id=self.iid, to="planned", reason="[Làm]"))
        else:
            L.submit(L.new_op("status", "human:dashboard", item_id=self.iid, to="planned", reason="giả"))

    def drain(self):
        reg = dict(self.ST.REGISTRY)
        with S.Store() as st:
            self.ST.reconcile(st)
            for _ in range(10):
                if E.work_once(st, "t", reg).get("status") == "idle":
                    break
            return self.ST.reconcile(st)

    def item(self):
        with L.Ledger(read_only=True) as lg:
            return lg.get(self.iid), lg.events(self.iid)

    def test_full_slice_to_draft_mr_and_shadow(self):
        self.plan()
        self.drain()
        it, ev = self.item()
        self.assertEqual(it["status"], "in_review")
        self.assertTrue(it["data"]["branch"].startswith("fix/steward-"))
        self.assertEqual(it["data"]["mrs"][0]["iid"], 7)
        self.assertEqual([t[0] for t in self.turns], ["ro", "rw"])
        self.assertIn("«NPE ở A»", self.turns[0][1])                            # ledger text goes in as data
        # the branch really reached origin with the agent's commit (uncommitted edits were committed)
        log = sh(self.origin, "git", "log", "--format=%s", it["data"]["branch"])
        self.assertIn(f"fix: wip ({self.iid})", log)
        mr = self.gl.created[0]
        self.assertTrue(mr["title"].startswith("Draft: Fix: NPE ở A"))
        self.assertIn("chưa kiểm", mr["description"])
        self.assertNotIn("Claude", mr["description"])
        notes = " ".join(str(e["data"].get("text")) for e in ev if e["op"] == "note")
        self.assertIn("§6 shadow: không merge", notes)
        self.assertNotIn("@ None", notes)
        self.assertIn("verify.ladder", notes)
        self.assertIn("work:%s:mr:7" % self.iid, [s["key"] for s in self.sent()])
        with L.Ledger(read_only=True) as lg:
            b = lg.budget(it["root_id"])
        self.assertEqual((b["fix_attempts"]["used"], b["mrs_opened"]["used"]), (1, 1))
        self.drain()                                                          # idempotent: nothing new
        self.assertEqual(len(self.gl.created), 1)

    def pair_policy(self, prod_body=None):
        os.makedirs(os.path.join(self.work, "policy"), exist_ok=True)
        with open(os.path.join(self.work, "policy", "repo.steward.json"), "w") as f:
            json.dump({"pair_branch": "prod"}, f)
        sh(self.clone, "git", "checkout", "-q", "-b", "prod")
        if prod_body is not None:                             # prod diverged on the very line the fix touches
            with open(os.path.join(self.clone, "A.java"), "w") as f:
                f.write(prod_body)
            sh(self.clone, "git", "commit", "-qam", "prod only")
        sh(self.clone, "git", "push", "-q", "origin", "prod")
        sh(self.clone, "git", "checkout", "-q", "develop")

    def test_pair_mr_for_release_branch_same_patch(self):
        self.pair_policy()
        self.plan()
        self.drain()
        it, ev = self.item()
        mrs = {m["target"] if m.get("target") else "develop": m for m in it["data"]["mrs"]}
        self.assertEqual(set(mrs), {"develop", "prod"})
        pr = [m for m in self.gl.created if m["target_branch"] == "prod"][0]
        self.assertTrue(pr["title"].startswith("Draft: Fix: NPE ở A") and pr["title"].endswith("(prod)"))
        self.assertIn("patch-id", pr["description"])
        self.assertNotIn("Claude", pr["description"])
        log = sh(self.origin, "git", "log", "--format=%B", mrs["prod"]["branch"])
        self.assertIn("cherry picked from commit", log)
        self.assertIn("prod", sh(self.origin, "git", "branch", "--contains", mrs["prod"]["sha"]))
        with L.Ledger(read_only=True) as lg:
            self.assertEqual(lg.budget(it["root_id"])["mrs_opened"]["used"], 2)
        self.assertEqual(it["status"], "in_review")
        self.drain()
        self.assertEqual(len(self.gl.created), 2)                               # idempotent

    def test_pair_decision_is_noted_but_only_develop_moves_the_item(self):
        self.pair_policy()
        self.plan()
        self.drain()
        prod = [m for m in self.gl.mrs if m["target_branch"] == "prod"][0]
        prod.update(state="merged", merged_by={"username": "lead"})
        with S.Store() as st:
            rec = self.ST.reconcile(st)
        self.assertIn({"item": self.iid, "mr": prod["iid"], "human": "merged", "pair": True}, rec["decided"])
        it, ev = self.item()
        self.assertEqual(it["status"], "in_review")                                 # prod merge ≠ item merged
        self.assertIn(f"MR cặp prod !{prod['iid']} merged bởi lead",
                      " ".join(str(e["data"].get("text")) for e in ev if e["op"] == "note"))
        with S.Store() as st:
            self.assertFalse(self.ST.reconcile(st).get("decided"))                   # once only
        [m for m in self.gl.mrs if m["target_branch"] == "develop"][0].update(state="merged",
                                                                            merged_by={"username": "me"})
        with S.Store() as st:
            self.ST.reconcile(st)
        self.assertEqual(self.item()[0]["status"], "merged")

    def test_pair_conflict_leaves_a_note_and_no_mr(self):
        self.pair_policy(prod_body="class A { int prodOnly; }\n")
        self.plan()
        self.drain()
        it, ev = self.item()
        self.assertEqual([m["target_branch"] for m in self.gl.created], ["develop"])
        notes = " ".join(str(e["data"].get("text")) for e in ev if e["op"] == "note")
        self.assertIn("cặp prod: cherry-pick", notes)
        self.assertEqual(it["status"], "in_review")                             # the develop MR still stands

    def test_dashboard_progress_cost_and_switch(self):
        self.plan()
        with S.Store() as st:                                   # an agent turn with measured cost on the fix task
            self.ST.reconcile(st)
            tid = st.list(kind=W.KIND_FIX)[0]["id"]
            from agent_skill_toolkit.workflows.execution import usage as U
            r = U.reserve(st, tid, "analyze", "claude", "sonnet", 60)
            U.settle(st, r["row"], 30, {"tokens_in": 1, "tokens_out": 500, "tokens_cache": 9, "cost_usd": 0.12})
        self.drain()
        import dashboard as DB
        out = DB.read_steward_item(self.iid)
        run = out["run"]
        self.assertEqual(run["cost_usd"], 0.12)
        self.assertEqual(run["tokens_out"], 500)
        self.assertEqual({t["kind"] for t in run["tasks"]}, {W.KIND_FIX, W.KIND_DELIVER})
        self.assertTrue(all(t["status"] == "done" for t in run["tasks"]))
        self.assertIn(self.iid, DB.read_steward()["runs"]["items"])
        self.assertFalse(out["steward_off"])
        self.assertEqual(DB.do_steward({"action": "switch", "on": False}), {"steward": "off"})
        self.assertTrue(DB.read_steward_runs()["off"])
        DB.do_steward({"action": "switch", "on": True})
        self.assertFalse(DB.read_steward_runs()["off"])

    def test_human_merge_is_followed_and_compared_with_shadow(self):
        self.plan()
        self.drain()
        self.gl.mrs[0].update(state="merged", merged_by={"username": "me"})
        with S.Store() as st:
            rec = self.ST.reconcile(st)
        self.assertEqual(rec["decided"], [{"item": self.iid, "mr": 7, "human": "merged", "agree": False}])
        it, ev = self.item()
        self.assertEqual(it["status"], "merged")
        self.assertIn("LỆCH", " ".join(str(e["data"].get("text")) for e in ev if e["op"] == "note"))
        from agent_skill_toolkit.workflows.steward import metrics as M
        sh = M.compute(7)["shadow"]
        self.assertEqual((sh["decided"], sh["agree"], sh["too_strict"], sh["too_loose"]), (1, 0, 1, 0))
        self.assertTrue(sh["strict_by_rule"])
        self.assertEqual(self.drain().get("decided"), None)                   # once only

    def test_human_close_goes_to_needs_human(self):
        self.plan()
        self.drain()
        self.gl.mrs[0].update(state="closed", closed_by={"username": "me"})
        with S.Store() as st:
            rec = self.ST.reconcile(st)
        self.assertTrue(rec["decided"][0]["agree"])                          # shadow said no, human closed
        self.assertEqual(self.item()[0]["status"], "needs_human")

    def test_unverified_human_label_is_not_work(self):
        self.plan(by_human=False)
        self.drain()
        it, ev = self.item()
        self.assertEqual(it["status"], "planned")
        self.assertEqual(self.turns, [])
        self.assertTrue(any(e["by"].startswith("unverified:") for e in ev))

    def test_not_fixable_goes_to_human(self):
        self.fixable = False
        self.plan()
        self.drain()
        it, _ = self.item()
        self.assertEqual(it["status"], "needs_human")
        self.assertEqual([t[0] for t in self.turns], ["ro"])                   # never coded
        self.assertEqual(self.gl.created, [])
        self.assertTrue(any("Cần bạn" in s["text"] for s in self.sent()))

    def test_off_switch(self):
        with S.Store() as st:
            st.set_setting(W.OFF_KEY, "now")
        self.plan()
        rec = self.drain()
        self.assertTrue(rec["off"])
        self.assertEqual(self.turns, [])


if __name__ == "__main__":
    unittest.main()
