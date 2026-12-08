"""Steward ledger ⓪ (workflows/steward/ledger.py, docs/design/repo-steward.md §4.0): dedupe, status machine,
budgets per root, decisions only a human answers, one writer + outbox, management-screen actions."""

import json
import os
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
runpy.run_path(str(ROOT / ".claude" / "skills" / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import human  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402

sys.path.insert(0, str(ROOT / ".claude" / "skills" / "dev-automation" / "tools"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {
            "STEWARD_LEDGER": os.path.join(self.tmp, "steward", "ledger.db"),
            "STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-a"),
            "TOOLKIT_HEADLESS": "", "TOOLKIT_AGENT_SANDBOXED": ""})
        self.env.start()
        self.lg = L.Ledger()

    def tearDown(self):
        self.lg.close()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def H(self):
        """The real human path (dashboard with its key) — never a `by` label."""
        return human.web_decision("human:test")

    def add(self, by="agent", **kw):
        kw.setdefault("project", "etask")
        kw.setdefault("title", "t")
        return self.lg.apply(L.new_op("add", by, **kw))


class TestAddDedupe(Base):
    def test_fingerprint_dedupes_and_raises_severity(self):
        a = self.add(fingerprint="log:X", severity="S3")
        b = self.add(fingerprint="log:X", severity="S1", evidence="again")
        self.assertTrue(a["created"])
        self.assertFalse(b["created"])
        self.assertEqual(a["id"], b["id"])
        it = self.lg.get(a["id"])
        self.assertEqual((it["seen_count"], it["severity"]), (2, "S1"))

    def test_closed_item_seen_again_reopens_and_counts(self):
        a = self.add(fingerprint="log:Y")
        self.lg.apply(L.new_op("status", "agent", item_id=a["id"], to="closed", reason="fixed", code="fixed"))
        self.assertEqual(self.lg.get(a["id"])["close_code"], "fixed")
        b = self.add(fingerprint="log:Y")
        self.assertTrue(b["reopened"])
        self.assertEqual(self.lg.get(a["id"])["status"], "reopened")
        self.assertEqual(self.lg.get(a["id"])["close_code"], "")           # reopened: no longer "fixed"
        self.assertEqual(self.lg.budget(a["id"])["auto_reopens"]["used"], 1)

    def test_same_uuid_is_applied_once(self):
        op = L.new_op("add", "agent", project="etask", title="x")
        self.lg.apply(op)
        self.assertTrue(self.lg.apply(op)["duplicate"])
        self.assertEqual(len(self.lg.list("etask")), 1)

    def test_bad_input_refused(self):
        with self.assertRaises(L.LedgerError):
            self.add(severity="S9")
        with self.assertRaises(L.LedgerError):
            self.add(title="")


class TestStatus(Base):
    def test_agent_moves_only_along_transitions(self):
        i = self.add()["id"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("status", "agent", item_id=i, to="merged"))
        self.lg.apply(L.new_op("status", "agent", item_id=i, to="planned"))
        self.assertEqual(self.lg.get(i)["status"], "planned")

    def test_human_force_needs_reason(self):
        i = self.add()["id"]
        with self.H():
            with self.assertRaises(L.LedgerError):
                self.lg.apply(L.new_op("status", "x", item_id=i, to="merged"))
            out = self.lg.apply(L.new_op("status", "x", item_id=i, to="merged", reason="merged by hand"))
        self.assertTrue(out["forced"])
        self.assertEqual(self.lg.events(i)[-1]["by"], "human:test")       # the real label, not the op's

    def test_by_label_is_not_a_human(self):
        """P1 r1: by='human:fake' from an agent must not force / answer / grant / confirm."""
        a, b = self.add(title="a")["id"], self.add(title="b")["id"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("status", "human:fake", item_id=a, to="merged", reason="x"))
        d = self.lg.apply(L.new_op("ask", "agent", item_id=a, question="q?"))["decision"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("answer", "human:fake", decision=d, answer="ok"))
        with self.assertRaises(L.LedgerError):
            self.lg.grant(a, "fix_attempts", 1, "human:fake", "x")
        self.lg.apply(L.new_op("link", "human:fake", a=a, b=b, rel="same_root", confirmed=True))
        self.assertNotEqual(self.lg.get(a)["root_id"], self.lg.get(b)["root_id"])
        with mock.patch.dict(os.environ, {"TOOLKIT_HEADLESS": "1"}), self.assertRaises(PermissionError):
            with self.H():
                pass

    def test_backup_is_consistent_daily_and_rotated(self):
        self.add(title="giữ lại")
        r = L.backup()
        self.assertTrue(r["made"])
        self.assertFalse(L.backup()["made"])                               # one per day
        d = os.path.dirname(r["backup"])
        for i in range(5):
            Path(d, f"ledger-2026010{i}.db").write_bytes(b"")
        L.backup(keep=3)
        self.assertEqual(len([f for f in os.listdir(d) if f.endswith(".db")]), 3)
        self.assertIn(os.path.basename(r["backup"]), os.listdir(d))         # the newest survives
        sync = os.path.join(os.path.dirname(L.ledger_path()), "ledger.sync.db")
        with L.Ledger(sync, read_only=True) as copy:
            self.assertEqual([i["title"] for i in copy.list("etask", status=None)], ["giữ lại"])

    def test_closing_needs_a_close_code(self):                            # §14: false alarms are counted by it
        i = self.add()["id"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("status", "agent", item_id=i, to="closed", reason="x"))
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("status", "agent", item_id=i, to="closed", reason="x", code="nope"))
        self.lg.apply(L.new_op("status", "agent", item_id=i, to="closed", reason="log cũ", code="not_a_bug"))
        self.assertEqual(self.lg.get(i)["close_code"], "not_a_bug")
        self.assertEqual(self.lg.events(i)[-1]["data"]["code"], "not_a_bug")

    def test_wontfix_defaults_its_code(self):
        i = self.add()["id"]
        with human.web_decision("human:test"):
            self.lg.apply(L.new_op("status", "human:test", item_id=i, to="wontfix", reason="chấp nhận"))
        self.assertEqual(self.lg.get(i)["close_code"], "wontfix")

    def test_closing_needs_reason(self):
        i = self.add()["id"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("status", "agent", item_id=i, to="closed"))

    def test_stale_page_refused(self):
        i = self.add()["id"]
        with self.assertRaises(RuntimeError):
            self.lg.apply(L.new_op("status", "agent", item_id=i, to="planned", expected_updated=1.0))


class TestBudget(Base):
    def test_exhausted_budget_moves_to_needs_human(self):
        i = self.add()["id"]
        for _ in range(3):
            self.lg.consume(i, "fix_attempts", "agent")
        with self.assertRaises(L.BudgetExhausted):
            self.lg.consume(i, "fix_attempts", "agent")
        self.assertEqual(self.lg.get(i)["status"], "needs_human")

    def test_only_human_grants(self):
        i = self.add()["id"]
        with self.assertRaises(L.LedgerError):
            self.lg.grant(i, "fix_attempts", 1, "agent", "please")
        with self.H():
            b = self.lg.grant(i, "fix_attempts", 2, "", "one more try")
        self.assertEqual(b["fix_attempts"]["limit"], 5)

    def test_confirmed_same_root_shares_budget(self):
        a, b = self.add(title="a")["id"], self.add(title="b")["id"]
        self.lg.apply(L.new_op("link", "agent", a=a, b=b, rel="same_root"))      # proposal only
        self.assertNotEqual(self.lg.get(a)["root_id"], self.lg.get(b)["root_id"])
        with self.H():
            self.lg.apply(L.new_op("link", "x", a=a, b=b, rel="same_root"))
        self.assertEqual(self.lg.get(a)["root_id"], self.lg.get(b)["root_id"])
        self.lg.consume(a, "mrs_opened", "agent")
        self.assertEqual(self.lg.budget(self.lg.get(b)["root_id"])["mrs_opened"]["used"], 1)

    def test_merging_roots_keeps_spent_budget_either_direction(self):
        """P1 r1: B used 3/3 fixes; after a confirmed same_root with A, the root must still show 3 used."""
        for direction in (0, 1):
            a, b = self.add(title=f"a{direction}")["id"], self.add(title=f"b{direction}")["id"]
            for _ in range(3):
                self.lg.consume(b, "fix_attempts", "agent")
            self.lg.consume(a, "mrs_opened", "agent")
            x, y = (a, b) if direction == 0 else (b, a)
            with self.H():
                self.lg.apply(L.new_op("link", "x", a=x, b=y, rel="same_root"))
            bud = self.lg.budget(self.lg.get(a)["root_id"])
            self.assertEqual((bud["fix_attempts"]["used"], bud["mrs_opened"]["used"]), (3, 1))
            with self.assertRaises(L.BudgetExhausted):
                self.lg.consume(a, "fix_attempts", "agent")


class TestDecisions(Base):
    def test_only_a_human_answers_once(self):
        i = self.add()["id"]
        d = self.lg.apply(L.new_op("ask", "agent", item_id=i, question="backfill?", options=["yes", "no"]))["decision"]
        with self.assertRaises(L.LedgerError):
            self.lg.apply(L.new_op("answer", "agent", decision=d, answer="yes"))
        with self.H():
            with self.assertRaises(L.LedgerError):
                self.lg.apply(L.new_op("answer", "x", decision=d, answer="maybe"))
            with self.assertRaises(RuntimeError):
                self.lg.apply(L.new_op("answer", "x", decision=d, answer="yes", rev=7))
            self.lg.apply(L.new_op("answer", "x", decision=d, answer="yes", rev=1))
            with self.assertRaises(RuntimeError):
                self.lg.apply(L.new_op("answer", "x", decision=d, answer="no"))
        self.assertEqual(self.lg.decisions(), [])


class TestWriterOutbox(Base):
    def test_other_machine_goes_to_outbox_then_imported(self):
        self.add(title="first")                                        # machine A becomes the writer
        self.lg.close()
        with mock.patch.dict(os.environ, {"STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-b")}):
            res = L.submit(L.new_op("add", "cli", project="etask", title="from B"))
            self.assertFalse(res["applied"])
            self.assertTrue(os.path.exists(res["outbox"]))
        self.lg = L.Ledger()
        out = L.import_outbox(self.lg)
        self.assertEqual((out["applied"], out["errors"]), (1, []))
        self.assertEqual(L.import_outbox(self.lg)["duplicate"], 1)          # idempotent: kept, not re-applied
        self.assertEqual(sorted(i["title"] for i in self.lg.list("etask")), ["first", "from B"])

    def test_outbox_never_carries_human_power(self):
        i = self.add(title="first")["id"]
        d = self.lg.apply(L.new_op("ask", "agent", item_id=i, question="q?"))["decision"]
        self.lg.close()
        with mock.patch.dict(os.environ, {"STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-b")}):
            with self.H(), self.assertRaises(L.LedgerError):                # refused, not queued to fail later
                L.submit(L.new_op("answer", "x", decision=d, answer="ok"))
            with self.H():
                L.submit(L.new_op("status", "x", item_id=i, to="merged", reason="forced on B"))
        self.lg = L.Ledger()
        with self.H():                                                   # even if the importer is a human
            out = L.import_outbox(self.lg)
        self.assertEqual(out["applied"], 0)
        self.assertEqual(len(out["errors"]), 1)
        self.assertEqual(self.lg.get(i)["status"], "new")

    def test_outbox_files_are_atomic_and_tmp_ignored(self):
        """P1 r1: one file per op (temp + rename); a crash leftover never hides a later op."""
        self.add(title="first")
        self.lg.close()
        with mock.patch.dict(os.environ, {"STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-b")}):
            p1 = L.submit(L.new_op("add", "cli", project="etask", title="one"))["outbox"]
            d = os.path.dirname(p1)
            with open(os.path.join(d, ".half.json.tmp"), "w") as f:
                f.write('{"uuid": "x", "op": "ad')                        # a crash mid-write
            with open(os.path.join(d, "0-broken.json"), "w") as f:
                f.write('{"uuid": "y"')                                    # a corrupt file is reported
            L.submit(L.new_op("add", "cli", project="etask", title="two"))
        self.lg = L.Ledger()
        out = L.import_outbox(self.lg)
        self.assertEqual(out["applied"], 2)
        self.assertEqual(len(out["errors"]), 1)
        self.assertIn("0-broken.json", out["errors"][0])

    def test_outbox_rename_is_followed_by_dir_fsync(self):
        """P1 r2: the directory is fsynced after the rename (POSIX) before submit reports the op saved."""
        self.add(title="first")
        self.lg.close()
        seen = []
        real = L._fsync_dir
        with mock.patch.dict(os.environ, {"STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-b")}), \
                mock.patch.object(L, "_fsync_dir", side_effect=lambda d: (seen.append(d), real(d))):
            p = L.submit(L.new_op("add", "cli", project="etask", title="one"))["outbox"]
        d = os.path.dirname(p)
        self.assertEqual(seen[-3:], [d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))])
        seen.clear()
        with mock.patch.dict(os.environ, {"STEWARD_MACHINE_ID_FILE": os.path.join(self.tmp, "mid-b")}), \
                mock.patch.object(L, "_fsync_dir", side_effect=lambda d: (seen.append(d), real(d))):
            L.submit(L.new_op("add", "cli", project="etask", title="two"))      # existing dir: parents still synced
        self.assertEqual(len(seen), 3)
        self.lg = L.Ledger()

    def test_machine_id_is_stable_and_outside_ledger(self):
        a = L.machine_id()
        self.assertEqual(a, L.machine_id())
        self.assertTrue(a.startswith("m-"))
        self.assertNotIn(os.path.dirname(L.ledger_path()), L.machine_id_file())

    def test_read_only_handle_never_writes(self):
        self.add()
        with L.Ledger(read_only=True) as ro:
            with self.assertRaises(L.NotWriter):
                ro.apply(L.new_op("add", "agent", project="etask", title="x"))

    def test_open_context(self):
        self.add(title="task_code null", severity="S1", env="prod")
        self.assertIn("task_code null", L.open_context("etask"))
        self.assertEqual(L.open_context("other"), "")


class TestDashboardActions(Base):
    def setUp(self):
        super().setUp()
        import dashboard as D
        self.D = D

    def test_work_button_plans_and_add(self):
        i = self.add()["id"]
        upd = self.lg.get(i)["updated"]
        r = self.D.do_steward({"action": "work", "id": i, "updated": upd})
        self.assertEqual((r["applied"], r["to"]), (True, "planned"))
        ev = self.lg.events(i)[-1]
        self.assertEqual(ev["by"], "human:dashboard")
        r = self.D.do_steward({"action": "add", "project": "etask", "title": "web", "severity": "S2"})
        self.assertTrue(r["created"])

    def test_bad_action_and_refusals_are_value_errors(self):
        with self.assertRaises(ValueError):
            self.D.do_steward({"action": "drop_table"})
        i = self.add()["id"]
        with self.assertRaises(ValueError):
            self.D.do_steward({"action": "status", "id": i, "to": "closed"})      # no reason

    def test_refused_under_agent(self):
        with mock.patch.dict(os.environ, {"TOOLKIT_HEADLESS": "1"}):
            with self.assertRaises(PermissionError):
                self.D.do_steward({"action": "add", "project": "etask", "title": "x"})

    def test_read_view(self):
        self.add(title="v", severity="S2")
        v = self.D.read_steward("etask")
        self.assertTrue(v["exists"])
        self.assertEqual(v["items"][0]["title"], "v")
        self.assertTrue(v["writer"]["is_writer"])
        self.assertIn("in_review", v["transitions"]["coding"])


class TestHttp(Base):
    """/steward + /api/steward through the real server: GET read-only, POST needs the edit key + same origin,
    and the page escapes ledger text (titles are untrusted)."""
    def setUp(self):
        super().setUp()
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        import dashboard as D
        self.D, self.ur = D, urllib.request
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), D.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        k = mock.patch.object(D.Handler, "edit_key", "k" * 24)
        k.start()
        self.addCleanup(k.stop)

    def req(self, path, body=None, key="k" * 24, origin=None):
        import urllib.error
        data = None if body is None else json.dumps(body).encode()
        r = self.ur.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method="POST" if data else "GET")
        if data is not None:
            r.add_header("Content-Type", "application/json")
            r.add_header("X-Dashboard-Key", key)
            r.add_header("Origin", origin or f"http://127.0.0.1:{self.port}")
        try:
            with self.ur.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_get_post_key_origin(self):
        self.lg.close()
        code, page = self.req("/steward")
        self.assertEqual(code, 200)
        self.assertIn(b"const esc", page)                                   # every ledger string goes through esc()
        code, _ = self.req("/api/steward", {"action": "add", "project": "etask", "title": "<img src=x onerror=1>"},
                           key="wrong" * 5)
        self.assertEqual(code, 403)
        code, _ = self.req("/api/steward", {"action": "add", "project": "etask", "title": "x"},
                           origin="http://evil.example")
        self.assertEqual(code, 403)
        code, out = self.req("/api/steward", {"action": "add", "project": "etask", "title": "<img src=x onerror=1>"})
        self.assertEqual((code, json.loads(out)["result"]["created"]), (200, True))
        code, out = self.req("/api/steward?project=etask")
        d = json.loads(out)
        self.assertEqual(d["data"]["items"][0]["title"], "<img src=x onerror=1>")   # stored as data, escaped on the page
        code, out = self.req("/api/steward", {"action": "answer", "decision": "D-nope", "answer": "x"})
        self.assertEqual(code, 404)
        self.lg = L.Ledger()


class TestMemoryDrafts(unittest.TestCase):
    def test_open_lines_become_drafts(self):
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, "memory"))
            with open(os.path.join(tmp, "memory", "MEMORY.md"), "w", encoding="utf-8") as f:
                f.write("# x\n- [etask fix](etask-fix.md) — MR !2079 develop chưa merge\n"
                        "- [done thing](done.md) — all merged\n")
            with mock.patch.dict(os.environ, {"WORK_DIR": tmp}):
                import issues
                d = issues.memory_drafts()
            self.assertEqual(len(d), 1)
            self.assertEqual((d[0]["project"], d[0]["fingerprint"]), ("etask", "memory:etask-fix.md"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
