#!/usr/bin/env python3
"""S2.5 rungs (repo-steward §5 ①, §6.5): compare red tests with the BASE commit, name-match test selection
without an index, and cross-review reuse by `git patch-id`. Real git + real subprocess test runs."""

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "auto-dev", "tools"))
import verify as V  # noqa: E402,F401  (bootstraps the runtime)
from agent_skill_toolkit.workflows.verify import ladder as L  # noqa: E402

PY = sys.executable
JUNIT = os.path.join(_ROOT, ".claude", "skills", "_runtime", "agent_skill_toolkit", "workflows", "verify",
                     "unittest_junit.py")


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True).stdout.strip()


class FakeStore:
    def __init__(self):
        self.s = {}

    def get_setting(self, k, default=None):
        return self.s.get(k, default)

    def set_setting(self, k, v, by=""):
        self.s[k] = v


class Ctx:
    def __init__(self):
        self.task = {"id": "t1"}
        self.store = FakeStore()

    def run(self, argv, timeout=3600, cwd=None, **kw):
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)


TEST = '''import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import calc
class T(unittest.TestCase):
    def test_add(self):
        self.assertEqual(calc.add(2, 3), 5)
    def test_old(self):
        self.assertEqual(1, 2)          # red on develop already
'''


class S25Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="s25-")
        self.repo = r = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(r, "src"))
        os.makedirs(os.path.join(r, "tests"))
        git(r, "init", "-q", "-b", "main")
        git(r, "config", "user.email", "t@t")
        git(r, "config", "user.name", "t")
        open(os.path.join(r, "src", "calc.py"), "w").write("def add(a, b):\n    return a + b\n")
        open(os.path.join(r, "tests", "test_calc.py"), "w").write(TEST)
        open(os.path.join(r, "tests", "test_other.py"), "w").write("import unittest\n")
        open(os.path.join(r, ".gitignore"), "w").write("build/\n__pycache__/\n")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "base")
        git(r, "checkout", "-q", "-b", "feat/x")
        mock.patch.dict(os.environ, {"TOOLKIT_STATE_DIR": self.tmp}).start()
        mock.patch.object(L, "_affected", return_value=None).start()      # no index: fallback must decide
        self.rung = {"name": "targeted", "kind": "affected_tests", "fallback": "name_match", "base_compare": True,
                     "junit": "build/junit.xml", "run": [PY, JUNIT, "-s", "tests", "-o", "build/junit.xml"]}
        self.job = {"repo": r, "base": "main", "branch": "feat/x"}

    def tearDown(self):
        mock.patch.stopall()

    def change(self, body):
        open(os.path.join(self.repo, "src", "calc.py"), "w").write(body)
        git(self.repo, "commit", "-qam", "change")

    def test_name_match_selection(self):
        self.change("def add(a, b):\n    return a + b  # x\n")
        self.assertEqual(L.name_matched_tests(self.repo, ["src/calc.py"]), [])          # calc ≠ test_calc prefix
        self.assertEqual(L.name_matched_tests(self.repo, ["src/calc.py", "tests/test_calc.py"]), ["tests/test_calc.py"])
        java = os.path.join(self.repo, "src", "main", "java")
        os.makedirs(java)
        tdir = os.path.join(self.repo, "src", "test", "java")
        os.makedirs(tdir)
        for f in ("FooTest.java", "FooNullStatusTest.java", "BarTest.java"):
            open(os.path.join(tdir, f), "w").write("class X {}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "java")
        self.assertEqual(L.name_matched_tests(self.repo, ["src/main/java/Foo.java"]),
                         ["src/test/java/FooNullStatusTest.java", "src/test/java/FooTest.java"])

    def test_red_only_on_base_too_is_preexisting(self):
        open(os.path.join(self.repo, "tests", "test_calc.py"), "a").write("# touched\n")
        git(self.repo, "commit", "-qam", "touch the test file so it is selected")
        res = L.rung_affected(Ctx(), self.rung, self.job)
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["selection"], "name_match")
        self.assertEqual(res["preexisting"], ["test_calc.T.test_old"])
        self.assertFalse(os.listdir(os.path.join(self.tmp, "verify-base")))           # throw-away worktree gone

    def test_new_red_stays_red_and_names_only_the_new_ones(self):
        open(os.path.join(self.repo, "src", "calc.py"), "w").write("def add(a, b):\n    return a - b\n")
        open(os.path.join(self.repo, "tests", "test_calc.py"), "a").write("# touched\n")
        git(self.repo, "commit", "-qam", "bug")
        res = L.rung_affected(Ctx(), self.rung, self.job)
        self.assertFalse(res["passed"])
        self.assertEqual(res["new_red"], ["test_calc.T.test_add"])
        self.assertEqual(res["preexisting"], ["test_calc.T.test_old"])
        self.assertTrue(res["summary"].startswith("NEW red"))

    def test_broken_run_without_reports_is_never_green(self):
        open(os.path.join(self.repo, "tests", "test_calc.py"), "a").write("# touched\n")
        git(self.repo, "commit", "-qam", "t")
        rung = dict(self.rung, run=[PY, "-c", "import sys; sys.exit(3)"])
        res = L.rung_affected(Ctx(), rung, self.job)
        self.assertFalse(res["passed"])
        self.assertIn("not compared", res["base_compare"])

    def test_cross_review_reused_by_patch_id(self):
        self.change("def add(a, b):\n    return b + a\n")
        calls = []

        def agent(ctx, role, prompt, cwd, timeout):
            calls.append(role)
            return '{"verdict": "GO", "findings": []}'
        ctx = Ctx()
        rung = {"name": "review", "kind": "cross_review", "role": "review_cross"}
        with mock.patch.object(L, "_agent", agent):
            a = L.rung_cross_review(ctx, rung, self.job)
            git(self.repo, "commit", "-q", "--amend", "-m", "same patch, new commit")      # new sha, same patch
            b = L.rung_cross_review(ctx, rung, self.job)
            self.change("def add(a, b):\n    return (b + a)\n")
            c = L.rung_cross_review(ctx, rung, self.job)
        self.assertEqual(len(calls), 2)
        self.assertTrue(b.get("cached"))
        self.assertEqual(a["patch_id"], b["patch_id"])
        self.assertNotEqual(a["patch_id"], c["patch_id"])

    def test_no_go_is_not_cached(self):
        self.change("def add(a, b):\n    return b + a\n")
        calls = []

        def agent(ctx, role, prompt, cwd, timeout):
            calls.append(1)
            return '{"verdict": "NO-GO", "findings": [{"severity": "HIGH", "file": "x", "line": 1, "title": "t"}]}'
        ctx = Ctx()
        with mock.patch.object(L, "_agent", agent):
            L.rung_cross_review(ctx, {"name": "r", "kind": "cross_review"}, self.job)
            L.rung_cross_review(ctx, {"name": "r", "kind": "cross_review"}, self.job)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
