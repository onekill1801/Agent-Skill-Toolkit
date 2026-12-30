"""Evidence for serious findings (mr-review/tools/review_evidence.py, pstack "interrogate" adapted): a blocker /
major finding carries a quote the machine finds in the code or a run the reviewer did; otherwise a human decides.
Off by default and pinned on the job at prepare."""

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "mr-review", "tools"))

import review_evidence as E  # noqa: E402
import review_post as rp  # noqa: E402
import review_rules as rr  # noqa: E402

SRC = "".join(f"  int f{i}() {{ return {i}; }}\n" for i in range(1, 40))
SRC_OLD = "class A {\n  Object x = repo.findOne(id);\n}\n"
SRC_NEW = "class A {\n  Object x = repo.findById(id).get();\n" + SRC + "}\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout


def finding(sev="major", line=2, evidence=None, **kw):
    f = {"severity": sev, "title": "t", "body": "b", "file": "src/A.java", "line": line, "side": "new", **kw}
    if evidence is not None:
        f["evidence"] = evidence
    return f


QUOTE = {"kind": "quote", "text": "Object x = repo.findById(id).get();"}
RUN = {"kind": "run", "cmd": "mvn -q test -Dtest=ATest", "exit": 1, "output": "NoSuchElementException",
       "expect": "404 when the id does not exist"}


class PureTest(unittest.TestCase):
    def test_parse_require(self):
        self.assertEqual(E.parse_require("blocker:run, major:quote,minor:bogus,:run"),
                         {"blocker": "run", "major": "quote"})

    def test_find_quote_whitespace_multiline_and_window(self):
        self.assertTrue(E.find_quote(SRC_NEW, "Object   x = repo.findById(id).get();"))
        self.assertTrue(E.find_quote(SRC_NEW, "class A {\n\n    Object x = repo.findById(id).get();", line=2))
        self.assertFalse(E.find_quote(SRC_NEW, "Object x = repo.findOne(id);"))
        self.assertTrue(E.find_quote(SRC_NEW, "int f30() { return 30; }", line=25, win=10))
        self.assertFalse(E.find_quote(SRC_NEW, "int f30() { return 30; }", line=2, win=10))   # far from the line
        self.assertFalse(E.find_quote(SRC_NEW, "   \n  "))


class CheckTest(unittest.TestCase):
    """check() with an in-memory reader (no git)."""

    job = {"diff_refs": {"base_sha": "B", "head_sha": "H"}, "evidence_mode": "on",
           "evidence_require": "blocker:run,major:quote"}

    @staticmethod
    def reader(sha, path):
        return {("H", "src/A.java"): SRC_NEW, ("B", "src/A.java"): SRC_OLD}.get((sha, path))

    def run_check(self, *findings):
        return E.check(self.job, {"findings": list(findings)}, self.reader)

    def test_quote_proves_a_major(self):
        r = self.run_check(finding(evidence=[QUOTE]))
        self.assertEqual((r["errors"], r["unproven"]), ([], []))
        self.assertEqual(r["proven"], [{"i": 0, "kind": "quote"}])

    def test_single_object_is_accepted(self):
        self.assertEqual(self.run_check(finding(evidence=QUOTE))["unproven"], [])

    def test_blocker_needs_a_run_a_quote_is_not_enough(self):
        r = self.run_check(finding("blocker", evidence=[QUOTE]))
        self.assertEqual(r["unproven"][0]["why"], "has quote, needs run")
        self.assertEqual(self.run_check(finding("blocker", evidence=[QUOTE, RUN]))["unproven"], [])

    def test_no_evidence_is_unproven_not_an_error(self):
        r = self.run_check(finding("major"), finding("minor"), finding("nit"))
        self.assertEqual(r["errors"], [])
        self.assertEqual([u["i"] for u in r["unproven"]], [0])          # minor / nit need nothing

    def test_quote_not_in_the_code_is_an_error(self):
        r = self.run_check(finding(evidence=[{**QUOTE, "text": "Object x = repo.findAll(id);"}]))
        self.assertTrue(any("quote not found" in e for e in r["errors"]))
        self.assertEqual(len(r["unproven"]), 1)

    def test_old_side_reads_base(self):
        old = {"kind": "quote", "text": "Object x = repo.findOne(id);", "side": "old"}
        self.assertEqual(self.run_check(finding(evidence=[old]))["errors"], [])
        self.assertTrue(self.run_check(finding(evidence=[{**old, "side": "new"}]))["errors"])

    def test_quote_in_another_file_at_head(self):
        other = {**QUOTE, "file": "src/Missing.java"}
        r = self.run_check(finding(evidence=[other]))
        self.assertEqual(r["errors"], [])                     # unreadable = unproven, not the reviewer's fault
        self.assertIn("cannot read", r["unproven"][0]["why"])

    def test_malformed_evidence(self):
        cases = [
            "x",
            [{"kind": "guess"}],
            [{"kind": "quote", "text": "}"}],                                  # too short to prove anything
            [{**QUOTE, "line": "2"}],
            [{"kind": "run", "cmd": "mvn test"}],                             # no output / expect
            [{**RUN, "exit": "1"}],
            [{k: v for k, v in RUN.items() if k != "exit"}],                 # exit is part of the observation
            [{**RUN, "exit": None}],
            [{**RUN, "exit": True}],
            [{**QUOTE, "file": "bad\x00path"}],
            [{**RUN, "output": "x" * (E.MAX_OUTPUT + 1)}],
        ]
        for ev in cases:
            with self.subTest(ev=ev):
                self.assertTrue(self.run_check(finding(evidence=ev))["errors"])

    def test_bad_severity_does_not_crash(self):
        for sev in ([], {}, None, 3):
            with self.subTest(sev=sev):
                self.assertEqual(self.run_check(finding(sev, evidence=[QUOTE]))["unproven"], [])

    def test_quote_without_any_file(self):
        f = finding(evidence=[QUOTE])
        f.pop("file")
        self.assertTrue(self.run_check(f)["errors"])


class RealGitTest(unittest.TestCase):
    """The default reader: git show <sha>:<path> in the job's worktree — never the working files."""

    @classmethod
    def setUpClass(cls):
        cls.repo = tempfile.mkdtemp(prefix="ev-repo-")
        g = lambda *a: _git(cls.repo, *a)  # noqa: E731
        g("init", "-q")
        g("config", "user.email", "t@t")
        g("config", "user.name", "t")
        os.makedirs(os.path.join(cls.repo, "src"))
        with open(os.path.join(cls.repo, "src", "A.java"), "w", encoding="utf-8") as f:
            f.write(SRC_OLD)
        g("add", "-A")
        g("commit", "-qm", "base")
        cls.base = g("rev-parse", "HEAD").strip()
        with open(os.path.join(cls.repo, "src", "A.java"), "w", encoding="utf-8") as f:
            f.write(SRC_NEW)
        g("commit", "-qam", "head")
        cls.head = g("rev-parse", "HEAD").strip()
        with open(os.path.join(cls.repo, "src", "A.java"), "w", encoding="utf-8") as f:
            f.write("class A { /* edited by a repro */ }\n")          # working file != head

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.repo, True)

    def setUp(self):
        self.job = {"id": "77-5", "iid": 5, "project_id": "77", "head_sha": self.head, "worktree": self.repo,
                    "diff_refs": {"base_sha": self.base, "head_sha": self.head}, "title": "t",
                    "source_branch": "f", "target_branch": "develop"}
        self.review = {"head_sha": self.head, "verdict": "COMMENT", "summary": "ok",
                       "findings": [finding(evidence=[QUOTE])]}
        self.unproven = {**self.review, "findings": [finding()]}
        self.wrong = {**self.review, "findings": [finding(evidence=[{**QUOTE, "text": "Object x = nope(id);"}])]}

    @contextlib.contextmanager
    def env(self, mode, **kw):
        """The flag AND a job prepared under it (mode + requirement pinned at prepare)."""
        with mock.patch.dict(os.environ, {"REVIEW_EVIDENCE": mode, "REVIEW_AUTO_POST": "auto",
                                          "REVIEW_AUTO_POST_PROJECTS": "*", **kw}):
            self.job.update(E.pin())
            yield

    def rules(self, review):
        note, inline = rp.payload(self.job, review)
        with mock.patch.object(rr, "posted_today", return_value=0):
            return rr.evaluate(self.job, note, inline, review)

    def test_nul_in_path_never_crashes_the_reader(self):
        self.assertIsNone(E._blob(self.repo, self.head, "bad\x00path"))
        bad = {**self.review, "findings": [finding(evidence=[{**QUOTE, "file": "bad\x00path"}])]}
        with self.env("shadow"):
            self.assertEqual(rp.validate(self.job, bad), [])

    def test_reads_head_blob_not_working_file(self):
        with self.env("on"):
            self.assertEqual(E.evaluate(self.job, self.review)["errors"], [])

    def test_off_changes_nothing(self):
        with self.env("off"):
            self.assertNotIn("evidence_mode", self.job)
            self.assertEqual(rp.validate(self.job, self.wrong), [])
            res = self.rules(self.unproven)
            self.assertTrue(res["auto_post"])
            self.assertNotIn("evidence", res)

    def test_shadow_reports_only(self):
        with self.env("shadow"):
            self.assertEqual(rp.validate(self.job, self.wrong), [])
            res = self.rules(self.unproven)
            self.assertTrue(res["auto_post"])
            self.assertEqual(len(res["evidence"]["unproven"]), 1)

    def test_on_wrong_quote_fails_validate_unproven_blocks_auto_post(self):
        with self.env("on"):
            self.assertTrue(any("quote not found" in e for e in rp.validate(self.job, self.wrong)))
            self.assertEqual(rp.validate(self.job, self.unproven), [])          # missing = human, not invalid
            self.assertFalse(self.rules(self.unproven)["auto_post"])
            self.assertTrue(self.rules(self.review)["auto_post"])

    def test_mode_is_pinned_flag_flip_does_not_change_the_verdict(self):
        with self.env("on"):
            pass
        with mock.patch.dict(os.environ, {"REVIEW_EVIDENCE": "off", "REVIEW_AUTO_POST": "auto",
                                          "REVIEW_AUTO_POST_PROJECTS": "*"}):
            self.assertFalse(self.rules(self.unproven)["auto_post"])

    def test_requirement_is_pinned(self):
        with self.env("on", REVIEW_EVIDENCE_REQUIRE="major:run"):
            pass
        with mock.patch.dict(os.environ, {"REVIEW_EVIDENCE_REQUIRE": "major:quote"}):
            self.assertEqual(E.evaluate(self.job, self.review)["unproven"][0]["needs"], "run")

    def test_text_posted_to_gitlab_is_unchanged(self):
        with self.env("on"):
            plain = {**self.review, "findings": [finding()]}
            self.assertEqual(rp.payload(self.job, self.review), rp.payload(self.job, plain))

    def test_preview_shows_the_evidence_line(self):
        with self.env("on"):
            self.assertIn("chưa chứng minh", E.summary_line(E.evaluate(self.job, self.unproven)))
            self.assertIn("đủ", E.summary_line(E.evaluate(self.job, self.review)))


if __name__ == "__main__":
    unittest.main()
