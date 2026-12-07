"""MR autofix loop, increment 3: push (CAS on reviewed_head, from the main repo), the "🔧 Vòng n" note, the
end-of-loop notices (✅ ⛔ ⚠️) and the coordinator hook."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "mr-review", "tools"))

import autofix as A  # noqa: E402
import autofix_round as R  # noqa: E402
import review_ws  # noqa: E402
from agent_skill_toolkit.workflows import engine as E  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)


class Pure(unittest.TestCase):
    def test_push_problem(self):
        self.assertEqual(R.push_problem(" ! [rejected] x -> x (stale info)"), "moved")
        self.assertEqual(R.push_problem("! [rejected] (non-fast-forward)"), "moved")
        self.assertEqual(R.push_problem("remote: GitLab: commit message must start with UPDATE_"), "")
        self.assertEqual(R.push_problem("fatal: unable to access"), "")

    def test_commit_prefix(self):
        self.assertEqual(R.commit_prefix({"autofix": {"commit_prefix": "UPDATE_"}}), "UPDATE_")
        self.assertEqual(R.commit_prefix({}), "")

    def test_round_note(self):
        d = {"iid": 7, "loop_id": "ab12", "n": 2, "reviewed_head": "a" * 40}
        items = [{"id": "R1.1", "severity": "major", "title": "Broker | lỗi"},
                 {"id": "R1.2", "severity": "minor", "title": "Thứ tự"}]
        w = {"sha": "b" * 40, "fixed": 1, "total": 2, "report": {
            "R1.1": {"status": "fixed", "reason": "timeout 2s"}, "R1.2": {"status": "disputed", "reason": "same key"}},
            "commits": ["c" * 40 + " UPDATE_fix(review r2): 1/2"], "red_fixes": 0,
            "verify": {"ran": [{"cmd": "mvn compile", "exit": 0}, {"cmd": "mvn test", "exit": 0}],
                       "tests": ["a.XTest"], "executed": 5}}
        body = R.round_note(d, items, w, "https://g/x/-/merge_requests/7")
        self.assertIn("Autofix vòng 2 — 1/2", body)
        self.assertIn("Broker \\| lỗi", body)                      # table cell escaped
        self.assertIn("✅ đã sửa", body)
        self.assertIn("❓ không đồng ý", body)
        self.assertIn("/diffs?commit_id=" + "c" * 40, body)
        self.assertIn("1 lớp test liên quan (CodeGraph), 5 ca chạy", body)
        self.assertTrue(body.rstrip().endswith(R.round_marker(d)))
        w["verify"]["tests"] = []
        self.assertIn("chỉ build", R.round_note(d, items, w, ""))

    def test_end_text(self):
        led = {"iid": 9, "loop_id": "L1", "rounds_used": 0, "title": "Perf: x"}
        self.assertEqual(A.end_text(led, {"do": "passed"}), (None, None))   # no fix round: nothing to add
        led["rounds_used"] = 2
        note, chat = A.end_text(led, {"do": "passed", "head": "f" * 40}, "https://u")
        self.assertIn("✅ Autofix xong sau 2 vòng", note)
        self.assertIn(A.end_marker(9, "L1"), note)
        self.assertIn("!9 (Perf: x)", chat)
        note, chat = A.end_text(led, {"do": "stopped", "open": [
            {"id": "R3.1", "severity": "blocker", "file": "a.java", "line": 3, "title": "NPE"}]})
        self.assertIn("**blocker** R3.1 `a.java:3` NPE", note)
        self.assertIn("còn 1 blocker/major", chat)
        note, chat = A.end_text(led, {"do": "needs_human", "why": "push failed"})
        self.assertIn("Lý do: push failed", note)
        self.assertIn("⚠️", chat)

    def test_my_request_latest_in_a_group(self):
        job = {"requests": [{"source": "fchat", "by_id": "me", "group": "g1", "at": 1},
                            {"source": "fchat", "by_id": "me", "group": "g2", "at": 5},
                            {"source": "fchat", "by_id": "other", "group": "g3", "at": 9},
                            {"source": "autofix", "at": 10}]}
        self.assertEqual(A.my_request(job, "me")["group"], "g2")
        self.assertEqual(A.my_request(job, "nobody"), {})

    def test_coordinator_registers_the_tick_hook(self):
        sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "auto-dev", "tools"))
        import coordinator
        reg, hooks, _ = coordinator.load_registry()
        self.assertIn(A.KIND, reg)
        self.assertIn(A.tick, hooks)
        _, hooks, _ = coordinator.load_registry(["verify"])
        self.assertNotIn(A.tick, hooks)


class Push(unittest.TestCase):
    """step_push against a real local 'remote': the CAS on reviewed_head is the only protection that matters."""

    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.remote = os.path.join(self.t, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", self.remote], check=True)
        self.main = os.path.join(self.t, "main")
        git(self.t, "init", "-q", "-b", "develop", "main")
        git(self.main, "config", "user.email", "t@t")
        git(self.main, "config", "user.name", "t")
        write(self.main, "src/main/java/a/Svc.java", "class Svc {}\n")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-qm", "base")
        self.base = git(self.main, "rev-parse", "HEAD")
        git(self.main, "push", "-q", self.remote, f"{self.base}:refs/heads/feature/x")
        # the disposable clone: depth 1 at base, branch autofix with the verified fix S
        self.clone = os.path.join(self.t, "clone")
        git(self.t, "init", "-q", "clone")
        git(self.clone, "config", "user.email", "t@t")
        git(self.clone, "config", "user.name", "t")
        git(self.clone, "fetch", "-q", "--depth", "1", pathlib.Path(self.main).resolve().as_uri(), "develop")
        git(self.clone, "checkout", "-q", "-B", "autofix", self.base)
        write(self.clone, "src/main/java/a/Svc.java", "class Svc { int x; }\n")
        git(self.clone, "commit", "-qam", "UPDATE_fix(review r1): 1/1")
        self.sha = git(self.clone, "rev-parse", "HEAD")
        self.ledger = {"loop_id": "L1", "status": "running", "rounds_used": 1, "waiting_head": self.base,
                       "rounds": [{"n": 1, "reviewed_head": self.base}]}
        self.live = self.base
        data = {"project_id": 1, "iid": 7, "loop_id": "L1", "n": 1, "reviewed_head": self.base}
        self.ctx = types.SimpleNamespace(data=data, outputs={
            "check": {"source_branch": "feature/x"}, "work": {"sha": self.sha, "clone": self.clone}})
        repo = review_ws.Repo(self.main, bare=False, use_token=False, kind="test")
        led = self
        self.patches = [
            mock.patch.object(R.rc, "gitlab_mr", lambda pid, iid: {"sha": led.live}),
            mock.patch.object(R, "live_check", lambda d: {"ok": True} if led.live == d["reviewed_head"]
                              else {"ended": "head moved"}),
            mock.patch.object(review_ws, "open_repo", lambda pid: repo),
            mock.patch.object(R.rc, "gitlab_project_info", lambda pid: {"http_url_to_repo": led.remote}),
            mock.patch.object(A, "load_ledger", lambda pid, iid: json.loads(json.dumps(led.ledger))),
            mock.patch.object(A, "save_ledger", lambda pid, iid, x: led.ledger.update(x) or x),
            mock.patch.object(A, "ledger_lock", lambda pid, iid: mock.MagicMock()),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def remote_head(self):
        return git(self.remote, "rev-parse", "refs/heads/feature/x")

    def test_push_moves_the_branch_and_reserves_first(self):
        out = R.step_push(self.ctx)
        self.assertEqual(out.get("pushed"), self.sha)
        self.assertEqual(self.remote_head(), self.sha)
        self.assertEqual(self.ledger["waiting_head"], self.sha)
        self.assertEqual(self.ledger["rounds"][0]["pushed_sha"], self.sha)
        self.assertEqual(git(self.main, "for-each-ref", "refs/autofix"), "")      # pin removed

    def test_resume_after_push_is_a_no_op(self):
        self.live = self.sha
        self.assertTrue(R.step_push(self.ctx).get("already"))

    def test_a_human_push_in_between_wins(self):
        # the branch moved on the server after the live check: the lease refuses, nothing is overwritten
        write(self.main, "README", "human\n")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-qm", "human")
        human = git(self.main, "rev-parse", "HEAD")
        git(self.main, "push", "-q", self.remote, f"{human}:refs/heads/feature/x")
        out = R.step_push(self.ctx)
        self.assertIn("ended", out)
        self.assertEqual(self.remote_head(), human)

    def test_head_moved_before_push(self):
        self.live = "d" * 40
        self.assertIn("ended", R.step_push(self.ctx))
        self.assertEqual(self.remote_head(), self.base)

    def test_loop_no_longer_running(self):
        self.ledger["status"] = "cancelled"
        self.assertIn("ended", R.step_push(self.ctx))
        self.assertEqual(self.remote_head(), self.base)

    def test_clone_not_at_verified_sha(self):
        self.ctx.outputs["work"]["sha"] = "e" * 40              # verified sha != the clone's branch
        with self.assertRaises(E.NeedsHuman):
            R.step_push(self.ctx)
        self.assertEqual(self.remote_head(), self.base)

    def test_guard_runs_on_the_main_repo(self):
        write(self.clone, "pom.xml", "<project/>\n")             # build config: protected
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "UPDATE_x")
        self.ctx.outputs["work"]["sha"] = git(self.clone, "rev-parse", "HEAD")
        with self.assertRaises(E.NeedsHuman):
            R.step_push(self.ctx)
        self.assertEqual(self.remote_head(), self.base)

    def test_try_never_pushes(self):
        self.ctx.data["try"] = True
        self.assertEqual(R.step_push(self.ctx), {"skipped": "try: no push"})
        self.assertEqual(self.remote_head(), self.base)


class Finish(unittest.TestCase):
    def test_notified_once(self):
        led = {"loop_id": "L1", "iid": 7, "rounds_used": 1, "status": "passed"}
        store = {"led": dict(led)}
        job = {"project_id": 1, "iid": 7, "web_url": "u",
               "requests": [{"source": "fchat", "by_id": "me", "group": "g", "at": 1}]}
        sent = []
        with mock.patch.object(A, "load_ledger", lambda p, i: dict(store["led"])), \
                mock.patch.object(A, "save_ledger", lambda p, i, x: store.update(led=x)), \
                mock.patch.object(A, "ledger_lock", lambda p, i: mock.MagicMock()), \
                mock.patch.object(A, "my_fchat_id", lambda: "me"), \
                mock.patch.object(R, "post_note", lambda *a: sent.append(("note", a[2])) or {"note_id": 1}), \
                mock.patch("review_post._send_one", lambda r, t: sent.append(("chat", t)) or ("sent", "")):
            out = A.finish(job, {"do": "passed", "head": "f" * 40})
            self.assertEqual(out["notified"]["fchat"], "sent")
            self.assertEqual([k for k, _ in sent], ["note", "chat"])
            self.assertEqual(A.finish(job, {"do": "passed"}), {"notified": "already"})
            self.assertEqual(len(sent), 2)

    def test_notify_target_survives_a_new_head(self):
        # after the bot's push the job's requests are only [{source: autofix}]: the ledger keeps the group
        store = {"led": {"loop_id": "L1", "iid": 7, "rounds_used": 1, "status": "passed",
                         "notify": {"group": "g", "by_id": "me", "by": "Me"}}}
        job = {"project_id": 1, "iid": 7, "requests": [{"source": "autofix", "at": 2}]}
        groups = []
        with mock.patch.object(A, "load_ledger", lambda p, i: dict(store["led"])), \
                mock.patch.object(A, "save_ledger", lambda p, i, x: store.update(led=x)), \
                mock.patch.object(A, "ledger_lock", lambda p, i: mock.MagicMock()), \
                mock.patch.object(A, "my_fchat_id", lambda: "me"), \
                mock.patch.object(R, "post_note", lambda *a: {"note_id": 1}), \
                mock.patch("review_post._send_one", lambda r, t: groups.append(r["group"]) or ("sent", "")):
            A.finish(job, {"do": "passed"})
        self.assertEqual(groups, ["g"])


if __name__ == "__main__":
    unittest.main()
