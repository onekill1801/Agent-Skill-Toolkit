"""Web dashboard (dev-automation/tools/dashboard.py): read-only, localhost-only, one failing section
never breaks the page; Store.reader never writes."""

import json
import os
import runpy
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
runpy.run_path(str(ROOT / ".claude" / "skills" / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import store as S  # noqa: E402

sys.path.insert(0, str(ROOT / ".claude" / "skills" / "dev-automation" / "tools"))
import dashboard as D  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        env = mock.patch.dict(os.environ, {"TOOLKIT_STORE": self.db, "TOOLKIT_STATE_DIR": self.tmp,
                                           "REVIEW_STATE_DIR": os.path.join(self.tmp, "rq")})
        env.start()
        self.addCleanup(env.stop)
        D._cache.update(accounts_at=0.0, accounts=None)


class ReaderTest(Base):
    def test_missing_db_is_not_created(self):
        with self.assertRaises(FileNotFoundError):
            S.Store.reader()
        self.assertFalse(os.path.exists(self.db))
        self.assertEqual(D.read_store()["exists"], False)
        self.assertFalse(os.path.exists(self.db))

    def test_reader_reads_but_cannot_write(self):
        with S.Store() as st:
            t = st.add("verify", "repo@feat", title="Kiểm nhánh feat")
            st.db.execute("update tasks set status='blocked', last_error='cần bạn xem' where id=?", (t["id"],))
        before = os.path.getmtime(self.db), os.path.getsize(self.db)
        r = S.Store.reader()
        try:
            self.assertEqual(r.get(t["id"])["title"], "Kiểm nhánh feat")
            with self.assertRaises(sqlite3.OperationalError):
                r.set_capacity(5)
        finally:
            r.close()
        out = D.read_store()
        self.assertTrue(out["exists"])
        row = next(x for x in out["rows"] if x["id"] == t["id"])
        self.assertEqual((row["status"], row["note"]), ("blocked", "cần bạn xem"))
        self.assertIn("capacity", out["settings"])
        self.assertEqual((os.path.getmtime(self.db), os.path.getsize(self.db)), before)


class CollectTest(Base):
    def test_one_failing_section_does_not_break_the_rest(self):
        with mock.patch.object(D, "read_accounts", return_value={"accounts": []}), \
                mock.patch.object(D.status_mod, "sect_daemons", side_effect=RuntimeError("boom")):
            data = D.collect()
        self.assertFalse(data["sections"]["daemons"]["ok"])
        self.assertIn("boom", data["sections"]["daemons"]["error"])
        self.assertNotIn("trace", data["sections"]["daemons"])                 # no traceback leaves
        self.assertTrue(data["sections"]["store"]["ok"])
        self.assertTrue(data["sections"]["accounts"]["ok"])
        json.dumps(data, default=str)                                   # always serialisable

    def test_secrets_in_free_text_are_redacted(self):
        tok = "glpat-" + "A" * 24
        with S.Store() as st:
            t = st.add("verify", "repo@feat", title=f"title {tok}")
            st.db.execute("update tasks set status='blocked', last_error=? where id=?",
                          (f"curl -H 'PRIVATE-TOKEN: {tok}' failed", t["id"]))
        with mock.patch.object(D, "read_accounts", side_effect=RuntimeError(f"orca said token={tok}")):
            text = json.dumps(D.collect(), default=str)
        self.assertNotIn(tok, text)
        self.assertIn("[REDACTED]", text)

    def test_every_string_is_redacted_except_generated_ids(self):
        tok = "glpat-" + "B" * 24
        out = D._clean({"resource": f"repo@{tok}", "branches": tok, "nested": [{"spec": tok}],
                        "id": "t-1", "status": "blocked"})
        self.assertNotIn(tok, json.dumps(out))
        self.assertEqual((out["id"], out["status"]), ("t-1", "blocked"))

    def test_done_24h_and_failures_are_not_capped_by_the_board_limit(self):
        import time as _t
        with S.Store() as st:
            bad = st.add("verify", "r@bad", title="hỏng")
            st.db.execute("update tasks set status='failed', last_error='exit 1', updated=? where id=?",
                          (_t.time() - 3600, bad["id"]))
            old = st.add("verify", "r@old", title="cũ")
            st.db.execute("update tasks set status='failed', updated=? where id=?", (_t.time() - 30 * 86400, old["id"]))
            for i in range(205):                                       # pushes the failure off the board
                t = st.add("verify", f"r@{i}", title=str(i))
                st.db.execute("update tasks set status='done' where id=?", (t["id"],))
        out = D.read_store()
        self.assertEqual(out["done_24h"], 205)
        self.assertNotIn(bad["id"], [r["id"] for r in out["rows"]])
        self.assertEqual([f["id"] for f in out["failed_recent"]], [bad["id"]])   # still "needs you"
        self.assertEqual(out["failed_window_count"], 1)

    def test_secret_in_a_dict_key_is_redacted(self):
        tok = "glpat-" + "D" * 24
        with S.Store() as st:
            t = st.add("verify", "r@x", title="x")
            st.db.execute("update tasks set status=? where id=?", (tok, t["id"]))   # status -> summary key
        sec = D._section(D.read_store)
        self.assertTrue(sec["ok"])
        self.assertNotIn(tok, json.dumps(sec))

    def test_secret_in_a_review_status_is_redacted(self):
        tok = "glpat-" + "C" * 24
        d = os.path.join(self.tmp, "rq", "jobs")
        os.makedirs(d)
        with open(os.path.join(d, "x.json"), "w", encoding="utf-8") as f:
            json.dump({"id": tok, "status": tok, "iid": 1}, f)
        self.assertNotIn(tok, json.dumps(D._section(D.read_reviews)))

    def test_approvals_follow_toolkit_state_dir(self):
        d = os.path.join(self.tmp, "tg_approvals")
        os.makedirs(d)
        with open(os.path.join(d, "abc.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "abc", "tool": "review_post", "status": "pending", "summary": "post review x-1",
                       "created": 1}, f)
        with open(os.path.join(d, "broken.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        out = D.read_approvals()
        self.assertEqual(([a["id"] for a in out["items"]], out["unreadable"]), (["abc"], 1))

    def test_forwards_read_without_creating_dirs_or_running_tools(self):
        with mock.patch("os.makedirs", side_effect=AssertionError("no mkdir")),                 mock.patch("subprocess.run", side_effect=AssertionError("no subprocess")):
            self.assertIsInstance(D.read_forwards()["forwards"], list)

    def test_accounts_get_a_bounded_orca_call(self):
        sys.path.insert(0, str(ROOT / ".claude" / "skills" / "auto-dev" / "tools"))
        import accounts as ACC
        with mock.patch.object(ACC.orca_adapter, "account_list", return_value={}) as al,                 mock.patch.object(ACC, "read_api_usage", return_value={}):          # no network in tests
            D.read_accounts()
        self.assertEqual(al.call_args.kwargs["timeout"], D.ORCA_TIMEOUT_S)


    def test_review_jobs_are_listed_without_creating_dirs(self):
        self.assertEqual(D.read_reviews(), {"jobs": [], "unreadable": 0})
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "rq")))
        d = os.path.join(self.tmp, "rq", "jobs")
        os.makedirs(d)
        with open(os.path.join(d, "etask-12.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "etask-12", "status": "awaiting_approval", "project_path": "g/etask", "iid": 12,
                       "title": "Fix NPE", "requests": [{"by": "dungpd15"}]}, f)
        with open(os.path.join(d, "bad.json"), "w", encoding="utf-8") as f:
            f.write("[1, 2")
        out = D.read_reviews()
        [j] = out["jobs"]
        self.assertEqual((j["mr"], j["status"], j["by"]), ("g/etask!12", "awaiting_approval", "dungpd15"))
        self.assertEqual(out["unreadable"], 1)                           # surfaced, not silently skipped


class SnapshotsTest(unittest.TestCase):
    def test_requests_never_build_and_fresh_is_coalesced(self):
        built = []
        gate = threading.Event()

        def build():
            built.append(threading.current_thread().name)
            gate.wait(2)
            return {"n": len(built)}
        snaps = D.Snapshots(build=build).start()
        gate.set()
        first = snaps.get()                                     # first request waits for the first build
        self.assertEqual(first["n"], 1)
        gate.clear()
        results = []
        threads = [threading.Thread(target=lambda: results.append(snaps.get(fresh=True, wait_s=3))) for _ in range(5)]
        [t.start() for t in threads]
        time.sleep(0.2)
        gate.set()
        [t.join(5) for t in threads]
        self.assertTrue(all(n == "dashboard-snapshots" for n in built))   # only the worker builds
        self.assertLessEqual(len(built), 3)                              # 5 fresh requests -> 1-2 rebuilds
        self.assertTrue(all(r["n"] >= 2 for r in results))

    def test_slow_build_does_not_block_a_normal_request(self):
        gate = threading.Event()
        calls = []

        def build():
            calls.append(1)
            if len(calls) > 1:
                gate.wait(5)                                    # the 2nd build hangs (slow orca)
            return {"n": len(calls)}
        snaps = D.Snapshots(build=build).start()
        snaps.get()
        snaps.wanted.set()                                      # a rebuild starts and hangs
        time.sleep(0.2)
        t0 = time.time()
        self.assertEqual(snaps.get()["n"], 1)                   # served the old snapshot at once
        self.assertLess(time.time() - t0, 0.5)
        t0 = time.time()
        snaps.get(fresh=True, wait_s=0.3)                       # fresh waits only its bound
        self.assertLess(time.time() - t0, 1.5)
        gate.set()

class HttpTest(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), D.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        p = mock.patch.object(D, "read_accounts", return_value={"accounts": []})
        p.start()
        self.addCleanup(p.stop)
        snaps = mock.patch.object(D.Handler, "snapshots", D.Snapshots(build=D.collect).start())
        snaps.start()
        self.addCleanup(snaps.stop)

    def get(self, path, method="GET", host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_page_and_state(self):
        code, h, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", h["Content-Type"])
        self.assertIn(b"Toolkit Dashboard", body)
        code, h, body = self.get("/api/state?fresh=1")
        self.assertEqual(code, 200)
        self.assertIn("store", json.loads(body)["sections"])
        self.assertEqual(h["Cache-Control"], "no-store")

    def test_foreign_host_write_methods_and_unknown_paths_refused(self):
        self.assertEqual(self.get("/api/state", host="evil.example:8765")[0], 403)
        self.assertEqual(self.get("/", host="localhost:1")[0], 200)
        for m in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.get("/api/state", method=m)[0], 405)
        self.assertEqual(self.get("/../.env")[0], 404)

    def test_binds_loopback_only(self):
        with mock.patch.object(D, "ThreadingHTTPServer") as srv:
            srv.return_value.serve_forever.side_effect = KeyboardInterrupt
            D.serve(9999)
        self.assertEqual(srv.call_args[0][0], ("127.0.0.1", 9999))


class TaskDetailTest(Base):
    def test_detail_has_timeline_checkpoints_actions_and_exact_revision(self):
        with S.Store() as st:
            t = st.add("verify", "repo@feat", title="Kiểm feat", data={"note": "glpat-" + "B" * 24})
            st.db.execute("update tasks set status='blocked', last_error='budget hết' where id=?", (t["id"],))
            upd = st.get(t["id"])["updated"]
        d = D.read_task(t["id"])
        self.assertEqual(d["task"]["status"], "blocked")
        self.assertEqual(d["task"]["updated"], upd)                       # revision token travels exactly
        self.assertIn("unblock", d["actions"])
        self.assertIn("cancel", d["actions"])
        self.assertEqual(d["events"][0]["kind"], "added")
        self.assertNotIn("B" * 24, json.dumps(d))                          # redacted
        self.assertIn("report_error", d["evidence"])                       # no real repo: reason, not a crash

    def test_missing_task_is_lookup_error(self):
        with S.Store():
            pass
        with self.assertRaises(LookupError):
            D.read_task("nope")

    def test_actions_follow_kind_markers(self):
        base = {"kind": "proposal", "status": "blocked"}
        self.assertEqual(D.actions_for({**base, "last_error": "candidate: x"})[:2], ["proposal_go", "proposal_reject"])
        self.assertEqual(D.actions_for({**base, "last_error": "adr ready: p"})[:2], ["proposal_accept", "proposal_reject"])
        self.assertIn("atask_accept", D.actions_for({"kind": "atask_intake", "status": "blocked", "last_error": "proposal: x"}))
        self.assertEqual(D.actions_for({"kind": "verify", "status": "failed", "last_error": "x"}), ["retry", "cancel"])
        self.assertEqual(D.actions_for({"kind": "verify", "status": "done", "last_error": ""}), [])


class ActionTest(Base):
    def _blocked(self, status="blocked"):
        with S.Store() as st:
            t = st.add("verify", f"repo@{status}", title="x")
            st.db.execute("update tasks set status=?, last_error='cần bạn', attempts=3 where id=?", (status, t["id"]))
            return t["id"], st.get(t["id"])["updated"]

    def test_unblock_retry_cancel_record_who_and_why(self):
        tid, upd = self._blocked()
        self.assertTrue(D.do_action({"id": tid, "action": "unblock", "updated": upd, "note": "đã sửa tay"})["ok"])
        with S.Store() as st:
            self.assertEqual(st.get(tid)["status"], "queued")
            ev = st.events(tid)[-1]
        self.assertEqual((ev["kind"], ev["data"]["by"], ev["data"]["note"]), ("unblocked", "human:dashboard", "đã sửa tay"))
        fid, fupd = self._blocked("failed")
        D.do_action({"id": fid, "action": "retry", "updated": fupd})
        with S.Store() as st:
            self.assertEqual((st.get(fid)["status"], st.get(fid)["attempts"]), ("queued", 0))
            cupd = st.get(fid)["updated"]
        with self.assertRaises(ValueError):                               # cancel needs a reason
            D.do_action({"id": fid, "action": "cancel", "updated": cupd})
        D.do_action({"id": fid, "action": "cancel", "updated": cupd, "note": "sai yêu cầu"})
        with S.Store() as st:
            self.assertEqual(st.get(fid)["status"], "cancelled")

    def test_stale_revision_and_wrong_action_change_nothing(self):
        tid, upd = self._blocked()
        with self.assertRaises(RuntimeError):
            D.do_action({"id": tid, "action": "unblock", "updated": upd - 1})
        with self.assertRaises(ValueError):
            D.do_action({"id": tid, "action": "retry", "updated": upd})       # not failed
        with self.assertRaises(ValueError):
            D.do_action({"id": tid, "action": "unblock"})                     # no revision given
        with S.Store() as st:
            self.assertEqual(st.get(tid)["status"], "blocked")

    def test_refused_when_dashboard_runs_under_an_agent(self):
        tid, upd = self._blocked()
        with mock.patch.dict(os.environ, {"TOOLKIT_HEADLESS": "1"}):
            with self.assertRaises(PermissionError):
                D.do_action({"id": tid, "action": "unblock", "updated": upd})
        with S.Store() as st:
            self.assertEqual(st.get(tid)["status"], "blocked")

    def test_web_decision_is_scoped_to_the_thread(self):
        from agent_skill_toolkit.core import human
        seen = {}
        with mock.patch.object(human, "isatty", return_value=False), human.web_decision("t"):
            human.require("x")                                                # this thread: allowed
            th = threading.Thread(target=lambda: seen.setdefault("other", human.web_by()))
            th.start()
            th.join()
        self.assertEqual(seen["other"], "")                                   # other threads: not
        with mock.patch.object(human, "isatty", return_value=False), self.assertRaises(PermissionError):
            human.require("x")                                                # after the block: not

    def test_assign_only_inside_work_and_validates_input(self):
        with mock.patch.dict(os.environ, {"WORK_DIR": os.path.join(self.tmp, "work")}):
            os.makedirs(os.path.join(self.tmp, "work", "wt", "etask", "feat"))
            with self.assertRaises(ValueError):
                D.do_assign({"kind": "verify", "repo": self.tmp})
            with self.assertRaises(ValueError):
                D.do_assign({"kind": "review_mr", "text": " "})
            with self.assertRaises(ValueError):
                D.do_assign({"kind": "shell"})
            repos = D.read_repos()["repos"]
        self.assertEqual([(r["project"], r["name"]) for r in repos], [("etask", "feat")])


class HttpWriteTest(HttpTest):
    def post(self, path, body, key="k" * 24, origin=True):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST",
                                     data=json.dumps(body).encode())
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("X-Dashboard-Key", key)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_action_needs_key_and_current_revision(self):
        with S.Store() as st:
            t = st.add("verify", "repo@x", title="x")
            st.db.execute("update tasks set status='blocked', last_error='y' where id=?", (t["id"],))
        with mock.patch.object(D.Handler, "edit_key", "k" * 24):
            code, h, body = self.get(f"/api/task?id={t['id']}")
            d = json.loads(body)["data"]
            self.assertEqual(self.post("/api/action", {"id": t["id"], "action": "unblock", "updated": d["task"]["updated"]},
                                       key="wrong" * 5)[0], 403)
            self.assertEqual(self.post("/api/action", {"id": t["id"], "action": "unblock",
                                                       "updated": d["task"]["updated"] + 5})[0], 409)
            code, out = self.post("/api/action", {"id": t["id"], "action": "unblock", "updated": d["task"]["updated"]})
            self.assertEqual((code, out["ok"]), (200, True))
            self.assertEqual(self.post("/api/action", {"id": "nope", "action": "unblock", "updated": 1})[0], 404)
        with mock.patch.object(D.Handler, "edit_key", ""):                    # --read-only: no writes at all
            self.assertEqual(self.post("/api/assign", {"kind": "verify"})[0], 403)
        self.assertEqual(self.get("/api/task?id=nope")[0], 404)

    def test_token_route_needs_key_and_never_returns_the_file(self):
        fake = mock.Mock()
        fake.web_start.return_value = {"account": "a", "url": "https://claude.ai/oauth/authorize?x", "expires_in_s": 900}
        fake.web_code.return_value = {"account": "a", "ok": True, "token": "sk-ant-oat01-…AAAA (108 ký tự)",
                                      "file": "/secret/path", "test": "ok"}
        fake.web_cancel.side_effect = LookupError("x")
        with mock.patch.object(D, "_tool", return_value=fake), mock.patch.object(D.Handler, "edit_key", "k" * 24):
            self.assertEqual(self.post("/api/token", {"op": "start", "account": "a"}, key="")[0], 403)
            code, out = self.post("/api/token", {"op": "start", "account": "a"})
            self.assertEqual((code, out["result"]["url"]), (200, "https://claude.ai/oauth/authorize?x"))
            code, out = self.post("/api/token", {"op": "code", "account": "a", "code": "c#s"})
            self.assertEqual(code, 200)
            self.assertNotIn("file", out["result"])
            fake.web_code.assert_called_once_with("a", "c#s", test=True)
            self.assertEqual(self.post("/api/token", {"op": "start", "account": "../x"})[0], 400)
            self.assertEqual(self.post("/api/token", {"op": "nope", "account": "a"})[0], 400)
            self.assertEqual(self.post("/api/token", {"op": "cancel", "account": "a"})[0], 404)


class ApprovalsDirTest(Base):
    def test_rc_config_follows_toolkit_state_dir(self):
        sys.path.insert(0, str(ROOT / ".claude" / "skills" / "remote-control" / "tools"))
        import rc_config
        self.assertEqual(os.path.normpath(rc_config.temp_dir()), os.path.join(self.tmp, "tg_approvals"))


if __name__ == "__main__":
    unittest.main()
