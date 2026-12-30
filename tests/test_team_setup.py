#!/usr/bin/env python3
"""team_setup.py: .env editing keeps comments/never duplicates; GitLab + aTask flows end to end against a fake
server in headless Chrome (skipped when no browser is installed)."""

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools"))
import team_setup as T  # noqa: E402

FAKE_GL = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJl"


class _H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/-/user_settings/personal_access_tokens"):
            # token appears a moment later, like after the member clicks "Create"
            return self._send(200, "<html><body><div id=x></div><script>setTimeout(()=>{"
                              f"document.getElementById('x').innerHTML='<input value=\"{FAKE_GL}\">'}},800)"
                              "</script></body></html>", "text/html")
        if self.path == "/api/v4/user":
            ok = self.headers.get("PRIVATE-TOKEN") == FAKE_GL
            return self._send(200 if ok else 401, {"username": "tester"} if ok else {"message": "401"})
        if self.path == "/api/account/tokens":
            ok = self.headers.get("Authorization") == f"Bearer {FAKE_JWT}"
            return self._send(200 if ok else 401, [] if ok else {"m": 401})
        if self.path == "/":
            return self._send(200, "<html><body><script>localStorage.setItem('junk','eyJx.eyJy.zz');"
                              f"setTimeout(()=>localStorage.setItem('jhi-authenticationToken','{FAKE_JWT}'),800)"
                              "</script></body></html>", "text/html")
        self._send(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/account/tokens" and self.headers.get("Authorization") == f"Bearer {FAKE_JWT}":
            assert all(s.endswith(":read") for s in body["scopes"])
            return self._send(201, {"token": "atk_test_123", "name": body["name"]})
        self._send(401, {})


class EnvFileTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ts-")
        self.env = os.path.join(self.d, ".env")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_set_env_replaces_in_place_and_appends(self):
        with open(self.env, "w") as fh:
            fh.write("# comment\nGITLAB_URL=https://x\nREVIEW_AUTO_POST=shadow   # note\n")
        T.set_env({"REVIEW_AUTO_POST": "off", "NEW_KEY": "v"}, self.env)
        txt = open(self.env).read()
        self.assertIn("# comment", txt)
        self.assertIn("REVIEW_AUTO_POST=off\n", txt)
        self.assertEqual(txt.count("REVIEW_AUTO_POST="), 1)
        self.assertIn("NEW_KEY=v", txt)
        self.assertEqual(T.read_env(self.env)["GITLAB_URL"], "https://x")

    def test_placeholders(self):
        for v in ["", "ATASK_BASE_URL", "https://gitlab.your-company.com", "<token>"]:
            self.assertTrue(T._placeholder(v), v)
        self.assertFalse(T._placeholder("https://gitlab.example.vn"))

    def test_status_never_prints_values(self):
        old = T.ENV
        T.ENV = self.env
        try:
            with open(self.env, "w") as fh:
                fh.write(f"GITLAB_PRIVATE_TOKEN={FAKE_GL}\n")
            out = json.dumps(T.cmd_status())
        finally:
            T.ENV = old
        self.assertNotIn(FAKE_GL, out)
        self.assertIn('"GITLAB_PRIVATE_TOKEN": "set"', out)


@unittest.skipUnless(T.find_browser(), "no Chrome/Chromium/Edge")
class BrowserFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ts-")
        self.old = (T.ENV, T.PROFILE)
        T.ENV, T.PROFILE = os.path.join(self.d, ".env"), os.path.join(self.d, "profile")
        os.environ["TEAM_SETUP_HEADLESS"] = "1"
        with open(T.ENV, "w") as fh:
            fh.write(f"GITLAB_URL={self.base}\nATASK_BASE_URL={self.base}\n")

    def tearDown(self):
        T.ENV, T.PROFILE = self.old
        os.environ.pop("TEAM_SETUP_HEADLESS", None)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_gitlab_token_read_from_page_written_and_verified(self):
        res = T.cmd_gitlab(timeout=40)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["gitlab_user"], "tester")
        self.assertNotIn(FAKE_GL, json.dumps(res))
        self.assertEqual(T.read_env(T.ENV)["GITLAB_PRIVATE_TOKEN"], FAKE_GL)

    def test_atask_pat_created_from_login_session(self):
        res = T.cmd_atask(timeout=40)
        self.assertTrue(res.get("ok"), res)
        self.assertNotIn("atk_test_123", json.dumps(res))
        self.assertEqual(T.read_env(T.ENV)["ATASK_PAT_TOKEN"], "atk_test_123")


if __name__ == "__main__":
    unittest.main()
