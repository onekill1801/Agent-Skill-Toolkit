"""MR autofix loop, increment 2: the strict test selector (cg.select_tests — an error is never "no test"),
the round's pure checks (branch, fixer report, guard, verify commands) and tick's task wiring."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "mr-review", "tools"))

import autofix as A  # noqa: E402
import autofix_round as R  # noqa: E402
import cg  # noqa: E402  (dev-automation tools are on sys.path via review_common)
from agent_skill_toolkit.workflows import engine as E  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)


class Repo(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        git(self.d, "init", "-q", "-b", "feature/x")
        git(self.d, "config", "user.email", "t@t")
        git(self.d, "config", "user.name", "t")
        write(self.d, "src/main/java/a/Svc.java", "class Svc { int f() { return 1; } }\n")
        write(self.d, "src/main/java/a/Ctl.java", "class Ctl { Svc s; }\n")
        write(self.d, "src/test/java/a/SvcTest.java", "class SvcTest { @Test void t() {} }\n")
        write(self.d, "src/test/java/a/CtlTest.java", "class CtlTest { @Test void t() {} }\n")
        write(self.d, "src/test/java/a/OtherTest.java", "class OtherTest { @Test void t() {} }\n")
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "base")
        self.base = git(self.d, "rev-parse", "HEAD")

    def commit(self, path, text, msg="change"):
        write(self.d, path, text)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", msg)
        return git(self.d, "rev-parse", "HEAD")

    def index(self, edges=(), skip=()):
        """A minimal codegraph.db: files (sha256 of content), one node per file, edges source->target file."""
        os.makedirs(os.path.join(self.d, ".codegraph"), exist_ok=True)
        con = sqlite3.connect(os.path.join(self.d, ".codegraph", "codegraph.db"))
        con.execute("create table files (path text primary key, content_hash text)")
        con.execute("create table nodes (id text primary key, file_path text)")
        con.execute("create table edges (id integer primary key, source text, target text, kind text)")
        for f in git(self.d, "ls-files").splitlines():
            if f in skip:
                continue
            with open(os.path.join(self.d, f), "rb") as fh:
                con.execute("insert into files values (?, ?)", (f, hashlib.sha256(fh.read()).hexdigest()))
            con.execute("insert into nodes values (?, ?)", (f, f))
        for s, t in edges:
            con.execute("insert into edges (source, target, kind) values (?, ?, 'calls')", (s, t))
        con.commit()
        con.close()
        git(self.d, "update-index", "--refresh")   # .codegraph is untracked: excluded below
        with open(os.path.join(self.d, ".git", "info", "exclude"), "a") as f:
            f.write(".codegraph/\n")


SVC, CTL = "src/main/java/a/Svc.java", "src/main/java/a/Ctl.java"
SVC_T, CTL_T = "src/test/java/a/SvcTest.java", "src/test/java/a/CtlTest.java"


class SelectorTest(Repo):
    """select_tests reads a FULL graph of an older commit (build_graph) — never a synced index."""

    def graph(self, edges=()):
        self.index(edges=edges)                      # graph of self.base (built before any change)
        return os.path.join(self.d, ".codegraph", "codegraph.db")

    def test_same_package_test_found_through_any_edge_up_to_two_hops(self):
        db = self.graph(edges=[(SVC_T, SVC), (CTL, SVC), (CTL_T, CTL)])
        head = self.commit(SVC, "class Svc { int f() { return 2; } }\n")
        out = cg.select_tests(self.d, db, self.base, head)
        self.assertEqual(out["files"], [SVC])
        self.assertEqual(out["tests"], [CTL_T, SVC_T])

    def test_ran_and_found_nothing_is_empty_not_error(self):
        db = self.graph()
        head = self.commit(SVC, "class Svc { int f() { return 2; } }\n")
        self.assertEqual(cg.select_tests(self.d, db, self.base, head)["tests"], [])

    def test_older_graph_counts_everything_since_it_as_changed(self):
        db = self.graph(edges=[(SVC_T, SVC), (CTL_T, CTL)])
        mid = self.commit(CTL, "class Ctl { Svc s; int g; }\n")      # round 1 (already pushed)
        head = self.commit(SVC, "class Svc {}\n")                        # round 2
        self.assertEqual(cg.select_tests(self.d, db, self.base, head)["tests"], [CTL_T, SVC_T])
        self.assertTrue(mid)

    def test_round_that_reverts_an_earlier_round_still_selects(self):
        db = self.graph(edges=[(CTL_T, CTL)])
        r1 = self.commit(CTL, "class Ctl { int g; }\n")                 # round 1 changed Ctl
        head = self.commit(CTL, "class Ctl { Svc s; }\n")               # round 2 restores it: net diff empty
        self.assertEqual(cg.select_tests(self.d, db, self.base, head)["tests"], [])
        self.assertEqual(cg.select_tests(self.d, db, self.base, head, also_since=r1)["tests"], [CTL_T])

    def test_deleted_code_still_finds_its_dependents(self):
        db = self.graph(edges=[(CTL_T, CTL)])
        os.remove(os.path.join(self.d, CTL))
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "rm")
        out = cg.select_tests(self.d, db, self.base, git(self.d, "rev-parse", "HEAD"))
        self.assertEqual(out["tests"], [CTL_T])

    def test_failed_git_diff_is_an_error_not_empty(self):
        db = self.graph()
        head = self.commit(SVC, "class Svc {}\n")
        with self.assertRaises(cg.SelectorError):
            cg.select_tests(self.d, db, "0" * 40, head)                # unknown commit: diff exits 128
        with self.assertRaises(cg.SelectorError):
            cg.changed_files(self.d, "HEAD~1", head)                   # not a sha

    def test_worktree_not_at_head_is_an_error(self):
        db = self.graph()
        mid = self.commit(SVC, "class Svc {}\n")
        self.commit(CTL, "class Ctl {}\n")
        with self.assertRaises(cg.SelectorError):
            cg.select_tests(self.d, db, self.base, mid)

    def test_too_many_tests_is_an_error_not_a_cut(self):
        db = self.graph(edges=[(SVC_T, SVC), (CTL_T, SVC), ("src/test/java/a/OtherTest.java", SVC)])
        head = self.commit(SVC, "class Svc {}\n")
        with self.assertRaises(cg.SelectorError):
            cg.select_tests(self.d, db, self.base, head, cap=2)

    def test_test_support_file_is_walked_through_not_selected(self):
        # etask!2084: TestTaskSchedulingUseCaseFactory (src/test, no @Test) was selected and "did not run";
        # the real tests behind it were never reached
        fac = "src/test/java/a/TestSvcFactory.java"
        base_t = "src/test/java/a/BaseSvcTest.java"
        self.commit(fac, "final class TestSvcFactory { static Svc create() { return new Svc(); } }\n", "factory")
        self.commit(base_t, "public abstract class BaseSvcTest { @Test void t() {} }\n", "abstract base")
        self.base = git(self.d, "rev-parse", "HEAD")
        db = self.graph(edges=[(fac, SVC), (base_t, SVC), (CTL_T, fac), ("src/test/java/a/OtherTest.java", base_t)])
        head = self.commit(SVC, "class Svc { int f() { return 2; } }\n")
        out = cg.select_tests(self.d, db, self.base, head)
        self.assertEqual(out["tests"], [CTL_T, "src/test/java/a/OtherTest.java"])

    def test_no_graph_is_an_error(self):
        head = self.commit(SVC, "class Svc {}\n")
        with self.assertRaises(cg.SelectorError):
            cg.select_tests(self.d, os.path.join(self.d, "nope.db"), self.base, head)


class BuildGraphTest(Repo):
    """build_graph: full `codegraph init` (stubbed here), then the index must be exactly the tracked code."""

    def run_build(self, mutate=None, dirty=False):
        def fake_run(args, cwd=None, timeout=0, input=None):
            self.index()                                   # what init would produce
            if mutate:
                con = sqlite3.connect(os.path.join(self.d, ".codegraph", "codegraph.db"))
                mutate(con)
                con.commit()
                con.close()
            return subprocess.CompletedProcess(args, 0, "", "")
        if dirty:
            write(self.d, SVC, "dirty\n")
        old_run, old_av = cg._run, cg.available
        cg._run, cg.available = fake_run, (lambda: True)
        try:
            return cg.build_graph(self.d, os.path.join(tempfile.mkdtemp(), "g.db"))
        finally:
            cg._run, cg.available = old_run, old_av

    def test_complete_index_is_copied_and_local_index_removed(self):
        g = self.run_build()
        self.assertEqual(g["commit"], self.base)
        self.assertTrue(os.path.isfile(g["db"]))
        self.assertFalse(os.path.exists(os.path.join(self.d, ".codegraph")))

    def test_missing_or_stale_file_in_index_is_an_error(self):
        with self.assertRaises(cg.SelectorError):
            self.run_build(lambda con: con.execute("delete from files where path=?", (CTL_T,)))
        with self.assertRaises(cg.SelectorError):
            self.run_build(lambda con: con.execute("update files set content_hash='old' where path=?", (CTL,)))
        with self.assertRaises(cg.SelectorError):
            self.run_build(lambda con: con.execute("insert into files values ('src/main/java/a/Gone.java', 'x')"))

    def test_dirty_worktree_is_refused(self):
        with self.assertRaises(cg.SelectorError):
            self.run_build(dirty=True)

    def _skip_dir_unless_opted_in(self, name):
        """codegraph's built-in skip of `name/` dirs, lifted by `!name/` in .git/info/exclude."""
        def mutate(con):
            excl = open(os.path.join(self.d, ".git", "info", "exclude"), encoding="utf-8").read().split()
            if f"!{name}/" not in excl:
                con.execute("delete from files where path like ?", (f"%/{name}/%",))
        return mutate

    def test_tracked_code_in_default_skipped_dir_is_opted_in(self):
        # etask!2139: module/reporting/coverage/*.java — codegraph skips any `coverage/` dir
        self.commit("src/main/java/a/coverage/Cov.java", "class Cov {}\n")
        g = self.run_build(self._skip_dir_unless_opted_in("coverage"))
        self.assertTrue(os.path.isfile(g["db"]))

    def test_unknown_skipped_dir_is_opted_in_on_retry(self):
        self.commit("src/main/java/a/weird/W.java", "class W {}\n")
        g = self.run_build(self._skip_dir_unless_opted_in("weird"))
        self.assertTrue(os.path.isfile(g["db"]))


class GuardTest(Repo):
    def test_production_change_passes(self):
        head = self.commit(SVC, "class Svc { int f() { return 2; } }\n")
        self.assertEqual(R.guard(self.d, self.base, head), [])

    def test_test_and_build_changes_are_refused(self):
        self.commit(SVC_T, "class SvcTest { void t() {} }\n")
        head = self.commit("pom.xml", "<project/>\n")
        bad = R.guard(self.d, self.base, head)
        self.assertTrue(any("SvcTest" in b for b in bad), bad)
        self.assertTrue(any("pom.xml" in b for b in bad), bad)

    def test_symlink_and_big_file_are_refused(self):
        os.symlink("/etc/passwd", os.path.join(self.d, "link"))
        write(self.d, "big.txt", "x" * (R.MAX_FILE_BYTES + 1))
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "bad")
        bad = R.guard(self.d, self.base, git(self.d, "rev-parse", "HEAD"))
        self.assertTrue(any("symlink" in b for b in bad), bad)
        self.assertTrue(any("1 MB" in b for b in bad), bad)

    def test_forbidden_change_reverted_later_is_still_refused(self):
        self.commit(SVC_T, "class SvcTest { void t() {} }\n", "touch test")
        head = self.commit(SVC_T, "class SvcTest {}\n", "revert it")           # net diff: nothing protected
        bad = R.guard(self.d, self.base, head)
        self.assertTrue(any("SvcTest" in b for b in bad), bad)

    def test_not_descending_is_refused(self):
        git(self.d, "checkout", "-q", "--orphan", "other")
        head = self.commit("x.txt", "x\n")
        self.assertIn("does not descend", R.guard(self.d, self.base, head)[0])


def mr(**kw):
    base = {"author": {"username": "me"}, "source_branch": "feature/1-x", "project_id": 5, "source_project_id": 5,
            "target_project_id": 5, "draft": False}
    return {**base, **kw}


class CheckTest(unittest.TestCase):
    def test_branch_rules(self):
        ok = lambda m, prot=(): R.branch_problem(m, "me", "main", list(prot))   # noqa: E731
        self.assertEqual(ok(mr()), "")
        self.assertIn("author", ok(mr(author={"username": "other"})))
        self.assertIn("draft", ok(mr(draft=True)))
        self.assertIn("fork", ok(mr(source_project_id=7)))
        self.assertIn("default", ok(mr(source_branch="main")))
        for b in ("develop", "prod", "uat", "release/1.2", "merge/rfc"):
            self.assertIn("long-lived", ok(mr(source_branch=b)), b)
        self.assertIn("protected", ok(mr(source_branch="feature/1-x"), prot=["feature/*"]))


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.p = os.path.join(tempfile.mkdtemp(), "r.json")

    def put(self, data):
        with open(self.p, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_valid_report(self):
        self.put({"R1.1": {"status": "fixed", "reason": "ok"}, "R1.2": {"status": "disputed"}})
        out = R.read_report(self.p, ["R1.1", "R1.2"])
        self.assertEqual(out["R1.2"]["status"], "disputed")

    def test_missing_id_or_bad_status_needs_human(self):
        self.put({"R1.1": {"status": "fixed"}, "R1.2": {"status": "maybe"}})
        with self.assertRaises(E.NeedsHuman):
            R.read_report(self.p, ["R1.1", "R1.2"])
        with self.assertRaises(E.NeedsHuman):
            R.read_report(self.p + ".nope", ["R1.1"])


class VerifyConfigTest(unittest.TestCase):
    def test_maven_default_and_trusted_override(self):
        d = tempfile.mkdtemp()
        c = R.verify_commands({"stack": {"build": "maven"}}, d)
        self.assertEqual(c["build"][:2], ["mvn", "-o"])
        self.assertIn("-Dtest={tests}", c["test"])
        c = R.verify_commands({"autofix": {"build": ["make"], "test": ["make", "t"]}}, d)
        self.assertEqual(c["build"], ["make"])
        with self.assertRaises(E.NeedsHuman):
            R.verify_commands({"stack": {"build": "npm"}}, d)

    def test_test_names_are_fully_qualified(self):
        self.assertEqual(R.test_names([SVC_T, "src/test/resources/x.json", "mod/src/test/kotlin/b/BTest.kt",
                                       "other/src/test/java/z/SvcTest.java"]),
                         ["a.SvcTest", "b.BTest", "z.SvcTest"])
        self.assertEqual(R.test_class("src/test/java/a/SvcTest.py"), "")       # same basename, not JVM
        self.assertEqual(R.test_class("tests/a/XTest.java"), "")              # not under a JVM test root


class VerifyRunTest(unittest.TestCase):
    def test_junit_counts(self):
        d = tempfile.mkdtemp()
        write(d, "m1/target/surefire-reports/TEST-a.b.SvcTest.xml",
              '<?xml version="1.0"?><testsuite name="a.b.SvcTest" tests="3" skipped="1">')
        write(d, "m2/target/surefire-reports/TEST-a.CtlTest.xml", '<testsuite tests="2" skipped="2" name="a.CtlTest">')
        self.assertEqual(R.junit_counts(d), {"a.b.SvcTest": 2, "a.CtlTest": 0})   # all skipped = did not run

    def test_old_reports_do_not_count(self):
        d = tempfile.mkdtemp()
        write(d, "target/surefire-reports/TEST-a.SvcTest.xml", '<testsuite name="a.SvcTest" tests="3">')
        old = os.path.join(d, "target/surefire-reports/TEST-a.SvcTest.xml")
        os.utime(old, (1000, 1000))
        self.assertEqual(R.junit_counts(d, since=2000), {})
        self.assertEqual(R.junit_counts(d), {"a.SvcTest": 3})

    def test_later_round_without_its_graph_needs_a_human(self):
        with self.assertRaises(E.NeedsHuman):
            R.ensure_graph(tempfile.mkdtemp(), {"project_id": 5, "iid": 9, "loop_id": "nope-x", "n": 2})

    def test_unmapped_or_silent_tests_need_a_human(self):
        class Ctx:
            def run(self, argv, timeout=0, cwd=None):
                return subprocess.CompletedProcess(argv, 0, "", "")
        d = tempfile.mkdtemp()
        git(d, "init", "-q")
        git(d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
        sha = git(d, "rev-parse", "HEAD")
        cmds = {"build": ["true"], "test": ["true", "{tests}"]}
        with self.assertRaises(E.NeedsHuman):          # a Python test cannot be run selectively: never dropped
            R.verify(Ctx(), d, sha, cmds, ["tests/test_x.py"])
        with self.assertRaises(E.NeedsHuman):          # runner exits 0 but no report for the selected class
            R.verify(Ctx(), d, sha, cmds, [SVC_T])
        self.assertTrue(R.verify(Ctx(), d, sha, cmds, [])["ok"])     # nothing selected: build only


class FakeStore:
    def __init__(self):
        self.added = []

    def add(self, kind, ref, **kw):
        self.added.append((kind, ref, kw))
        return {"id": "t1", "duplicate": False}


class ExecuteTest(unittest.TestCase):
    def test_start_round_creates_one_task_per_ref_with_entry(self):
        st = FakeStore()
        led = {"loop_id": "L", "rounds": [{"n": 1, "reviewed_head": "a" * 40, "task_ref": "autofix:5-9:L:1",
                                           "entry": {"round": 2, "review_file": "/r"}}]}
        out = A.execute(st, led, {"project_id": 5, "iid": 9}, {"do": "start_round", "n": 1})
        self.assertEqual(out, {"task": "t1"})
        kind, ref, kw = st.added[0]
        self.assertEqual((kind, ref, kw["resource"]), (A.KIND, "autofix:5-9:L:1", "mr:5-9"))
        self.assertEqual(kw["data"]["entry"]["round"], 2)

    def test_round_records_posted_entry(self):
        h = "1" * 40
        led, _ = A.decide({}, {"project_id": 5, "iid": 9}, {"state": "opened", "sha": h}, 100, False, now=1)
        j = {"project_id": 5, "iid": 9, "posted_rounds": [{"status": "posted", "head_sha": h, "posted_at": 5,
                                                            "round": 3, "review_file": "/r", "review_file_sha": "x"}]}
        led, act = A.decide(led, j, {"state": "opened", "sha": h}, 100, False, now=2,
                            findings_of=lambda e: {"items": [], "blocking": 1, "error": ""})
        self.assertEqual(act["do"], "start_round")
        self.assertEqual(led["rounds"][0]["entry"], {"round": 3, "head_sha": h, "review_file": "/r",
                                                     "review_file_sha": "x"})


class EndedTest(unittest.TestCase):
    """toolkit#I-uqn6g: a blocked round whose MR merged / closed meanwhile is closed by the coordinator hook."""

    def setUp(self):
        from unittest import mock
        from agent_skill_toolkit.core import store as S
        self.tmp = tempfile.mkdtemp(prefix="ended-")
        mock.patch.dict(os.environ, {"TOOLKIT_STORE": os.path.join(self.tmp, "t.db"),
                                     "TOOLKIT_STATE_DIR": self.tmp}).start()
        self.addCleanup(mock.patch.stopall)
        R._ENDED_CHECKED.clear()
        self.states = {}
        mock.patch.object(R.rc, "gitlab_mr", side_effect=lambda pid, iid: {"state": self.states[iid]}).start()
        self.st = S.Store()
        self.ids = {}
        for iid in (1, 2, 3):
            t = self.st.add(R.KIND, f"autofix:9-{iid}:x:1", title=f"r {iid}", data={"project_id": 9, "iid": iid})
            claimed = self.st.claim("w", (R.KIND,), 60)
            self.st.block(claimed["id"], claimed["lease_token"], "red and the fixer changed nothing")
            self.ids[iid] = t["id"]

    def status(self, iid):
        return self.st.get(self.ids[iid])["status"]

    def test_merged_and_closed_are_closed_open_stays(self):
        self.states.update({1: "merged", 2: "closed", 3: "opened"})
        out = R.reconcile_ended(self.st)["autofix_ended"]
        self.assertEqual(sorted(o["closed"] for o in out), ["MR closed", "MR merged"])
        self.assertEqual([self.status(i) for i in (1, 2, 3)], ["cancelled", "cancelled", "blocked"])

    def test_gitlab_is_asked_at_most_once_per_interval(self):
        self.states.update({1: "opened", 2: "opened", 3: "opened"})
        R.reconcile_ended(self.st)
        self.states[1] = "merged"
        self.assertEqual(R.reconcile_ended(self.st)["autofix_ended"], [])    # throttled


if __name__ == "__main__":
    unittest.main()
