#!/usr/bin/env python3
"""Set up .env for a team member — they only log in and click; the token never reaches the chat.

Usage:
  python team_setup.py status                      # which keys are set (yes/no only, never values)
  python team_setup.py defaults                    # create .env from .env.sample + team URLs + safe member settings
  python team_setup.py gitlab [--timeout 600]      # open GitLab "new token" page (name + scopes prefilled);
                                                   #   the member clicks "Create" -> token is read from the page,
                                                   #   written to .env, checked with /api/v4/user
  python team_setup.py atask  [--timeout 600]      # open aTask; the member logs in -> a read-only PAT is created
                                                   #   with their session, written to .env, checked
  python team_setup.py all                         # defaults + gitlab + atask (atask skipped if no ATASK_BASE_URL)

How it works: launches a SEPARATE Chrome/Chromium/Edge profile (temp/team-setup-browser) with a local-only DevTools
port, so it never touches the member's everyday browser profile. The script — not the agent — reads the token from
that page and writes it to .env. Output only says which key was written and whose account it belongs to.

Team defaults (non-secret URLs) come from docs/team/defaults.json.
"""

import argparse
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "tchat-automation", "tools"))
from ws_client import WebSocket  # noqa: E402  (stdlib RFC 6455 client)

ENV = os.path.join(_ROOT, ".env")
SAMPLE = os.path.join(_ROOT, ".env.sample")
DEFAULTS = os.path.join(_ROOT, "docs", "team", "defaults.json")
PROFILE = os.path.join(_ROOT, "temp", "team-setup-browser")

SAFE = {                     # member settings: drafts only, ask before every write, no background automation
    "REVIEW_AUTO_POST": "off",
    "TOOLKIT_GUARD_ASK": "on",
    "MR_AUTOFIX": "off",
    "STEWARD_NOTIFY": "off",
}
GITLAB_SCOPES = ["read_api", "read_repository"]
ATASK_SCOPES = ["task:read", "checklist:read", "comment:read", "workspace:read", "project:read", "sprint:read",
                "list:read"]
TOKEN_NAME = "agent-toolkit"
GLPAT = re.compile(r"glpat-[A-Za-z0-9_\-]{20,}")


# ---------------------------------------------------------------- .env (values never printed)

def read_env(path=None) -> dict:
    path = path or ENV
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for ln in fh:
            m = re.match(r"^\s*([A-Z][A-Z0-9_]*)=(.*)$", ln.rstrip("\n"))
            if m:
                v = re.sub(r"\s+#.*$", "", m.group(2)).strip().strip('"').strip("'")
                out[m.group(1)] = v
    return out


def set_env(updates: dict, path=None) -> list:
    """Replace KEY=... lines in place (first occurrence), append missing ones. Keeps comments and order."""
    path = path or ENV
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    done = set()
    for i, ln in enumerate(lines):
        m = re.match(r"^\s*([A-Z][A-Z0-9_]*)=", ln)
        if m and m.group(1) in updates and m.group(1) not in done:
            lines[i] = f"{m.group(1)}={updates[m.group(1)]}"
            done.add(m.group(1))
    missing = [k for k in updates if k not in done]
    if missing:
        lines += ["", "# --- team_setup.py ---"] + [f"{k}={updates[k]}" for k in missing]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return sorted(updates)


def _placeholder(v: str) -> bool:
    return not v or v.isupper() and "_" in v or "your-company" in v or v.startswith("<")


def load_defaults() -> dict:
    try:
        with open(DEFAULTS, encoding="utf-8") as fh:
            return {k: v for k, v in json.load(fh).items() if not k.startswith("_")}
    except (OSError, ValueError):
        return {}


def cmd_defaults() -> dict:
    created = False
    if not os.path.exists(ENV):
        shutil.copyfile(SAMPLE, ENV)
        created = True
    cur = read_env()
    upd = dict(SAFE)
    for k, v in load_defaults().items():
        if _placeholder(cur.get(k, "")):
            upd[k] = v
    set_env(upd)
    return {"ok": True, "env_created": created, "written": sorted(upd)}


def cmd_status() -> dict:
    cur = read_env()
    keys = ["GITLAB_URL", "GITLAB_PRIVATE_TOKEN", "ATASK_BASE_URL", "ATASK_PAT_TOKEN", "AZURE_DEVOPS_PAT",
            *SAFE]
    return {"env_exists": os.path.exists(ENV),
            "keys": {k: ("set" if not _placeholder(cur.get(k, "")) else "missing") for k in keys},
            "safe_settings_ok": all(cur.get(k, "").lower() == v for k, v in SAFE.items())}


# ---------------------------------------------------------------- HTTP

def _ctx(cur):
    if str(cur.get("SSL_VERIFY", "true")).lower() in ("false", "0", "no"):
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        return c
    return None


def http(method, url, headers=None, body=None, cur=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(cur or {})) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]


# ---------------------------------------------------------------- browser (separate profile + DevTools)

def find_browser():
    names = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "msedge",
             "chrome"]
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
    ]
    return next((c for c in cands if os.path.exists(c)), None)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Browser:
    def __init__(self, url):
        exe = find_browser()
        if not exe:
            raise SystemExit(json.dumps({"error": True, "message": "Không tìm thấy Chrome/Chromium/Edge trên máy."}))
        os.makedirs(PROFILE, exist_ok=True)
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [exe, f"--user-data-dir={PROFILE}", f"--remote-debugging-port={self.port}",
             "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
             "--new-window", *(["--headless=new"] if os.environ.get("TEAM_SETUP_HEADLESS") else []), url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(60):
            try:
                urllib.request.urlopen(self.base + "/json/version", timeout=1).read()
                return
            except OSError:
                time.sleep(0.5)
        raise SystemExit(json.dumps({"error": True, "message": "Trình duyệt không mở cổng DevTools."}))

    def pages(self):
        with urllib.request.urlopen(self.base + "/json/list", timeout=3) as r:
            return [p for p in json.loads(r.read()) if p.get("type") == "page"]

    def evaluate(self, page, expr):
        ws = WebSocket(page["webSocketDebuggerUrl"], timeout=5)
        try:
            ws.send_text(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                     "params": {"expression": expr, "returnByValue": True}}))
            while True:
                msg = ws.recv()
                if msg is None:
                    return None
                d = json.loads(msg)
                if d.get("id") == 1:
                    return ((d.get("result") or {}).get("result") or {}).get("value")
        finally:
            ws.close()

    def close(self):
        try:
            self.proc.terminate()
        except OSError:
            pass


def _scan_pages(br, expr, host, accept, timeout):
    """Poll every tab on `host` with `expr` until accept(value) returns a non-None result."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            for p in br.pages():
                if host and host not in (p.get("url") or ""):
                    continue
                try:
                    got = accept(br.evaluate(p, expr))
                except (OSError, ValueError):
                    got = None
                if got is not None:
                    return got
        except OSError:
            pass
        time.sleep(1.5)
    return None


def _say(msg):
    print(msg, file=sys.stderr, flush=True)       # progress for the human; stdout stays JSON


# ---------------------------------------------------------------- GitLab

_GL_EXPR = r"""(() => {
  const re = /glpat-[A-Za-z0-9_\-]{20,}/;
  for (const e of document.querySelectorAll('input,textarea,code,[data-clipboard-text]')) {
    const v = e.value || e.getAttribute('data-clipboard-text') || e.textContent || '';
    const m = v.match(re); if (m) return m[0];
  }
  return null;
})()"""


def gitlab_token_url(base):
    q = urllib.parse.urlencode({"name": TOKEN_NAME, "scopes": ",".join(GITLAB_SCOPES)})
    return base.rstrip("/") + "/-/user_settings/personal_access_tokens?" + q


def cmd_gitlab(timeout) -> dict:
    cur = read_env()
    base = cur.get("GITLAB_URL", "")
    if _placeholder(base):
        return {"error": True, "message": "Chưa có GITLAB_URL — chạy `team_setup.py defaults` trước."}
    br = Browser(gitlab_token_url(base))
    _say("Trên cửa sổ trình duyệt vừa mở: đăng nhập GitLab (nếu được hỏi), kiểm tên + quyền đã điền sẵn, "
         "rồi bấm nút tạo token. Không cần copy gì.")
    host = urllib.parse.urlparse(base).hostname
    try:
        tok = _scan_pages(br, _GL_EXPR, host, lambda v: v if isinstance(v, str) and GLPAT.fullmatch(v) else None,
                          timeout)
    finally:
        br.close()
    if not tok:
        return {"error": True, "message": f"Hết {timeout}s mà chưa thấy token mới trên trang GitLab."}
    st, me = http("GET", base.rstrip("/") + "/api/v4/user", {"PRIVATE-TOKEN": tok}, cur=cur)
    if st != 200 or not isinstance(me, dict):
        return {"error": True, "message": f"Đã đọc được token nhưng GitLab trả {st}; chưa ghi vào .env."}
    set_env({"GITLAB_PRIVATE_TOKEN": tok})
    return {"ok": True, "written": ["GITLAB_PRIVATE_TOKEN"], "gitlab_user": me.get("username"),
            "scopes": GITLAB_SCOPES}


# ---------------------------------------------------------------- aTask

_STORAGE_EXPR = r"""(() => {
  const out = [];
  for (const s of [localStorage, sessionStorage]) {
    for (let i = 0; i < s.length; i++) { const v = s.getItem(s.key(i)) || ''; out.push(v); }
  }
  out.push(document.cookie || '');
  return out.join('\n');
})()"""
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")


def cmd_atask(timeout) -> dict:
    cur = read_env()
    base = cur.get("ATASK_BASE_URL", "")
    if _placeholder(base):
        return {"error": True, "message": "Chưa có ATASK_BASE_URL — bỏ qua aTask hoặc chạy `defaults` trước."}
    base = base.rstrip("/")
    br = Browser(base)
    _say("Trên cửa sổ trình duyệt vừa mở: đăng nhập aTask như bình thường. Đăng nhập xong là xong, không cần bấm gì thêm.")
    host = urllib.parse.urlparse(base).hostname

    def session(blob):
        for jwt in _JWT.findall(blob or ""):
            st, _ = http("GET", base + "/api/account/tokens", {"Authorization": f"Bearer {jwt}"}, cur=cur)
            if st == 200:
                return jwt
        return None

    try:
        jwt = _scan_pages(br, _STORAGE_EXPR, host, session, timeout)
    finally:
        br.close()
    if not jwt:
        return {"error": True, "message": f"Hết {timeout}s mà chưa thấy phiên đăng nhập aTask dùng được."}
    st, res = http("POST", base + "/api/account/tokens", {"Authorization": f"Bearer {jwt}"},
                   {"name": TOKEN_NAME, "scopes": ATASK_SCOPES}, cur=cur)
    tok = res.get("token") if isinstance(res, dict) else None
    if st not in (200, 201) or not tok:
        return {"error": True, "message": f"aTask không tạo được PAT (HTTP {st})."}
    set_env({"ATASK_PAT_TOKEN": tok})
    return {"ok": True, "written": ["ATASK_PAT_TOKEN"], "scopes": ATASK_SCOPES,
            "note": "PAT chỉ đọc; cần ghi task thì tạo lại với scope write."}


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "defaults", "gitlab", "atask", "all"])
    ap.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args(argv)
    if a.cmd == "status":
        res = cmd_status()
    elif a.cmd == "defaults":
        res = cmd_defaults()
    elif a.cmd == "gitlab":
        res = cmd_gitlab(a.timeout)
    elif a.cmd == "atask":
        res = cmd_atask(a.timeout)
    else:
        res = {"defaults": cmd_defaults(), "gitlab": cmd_gitlab(a.timeout)}
        res["atask"] = (cmd_atask(a.timeout) if not _placeholder(read_env().get("ATASK_BASE_URL", ""))
                        else {"skipped": "no ATASK_BASE_URL"})
        res["status"] = cmd_status()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 1 if isinstance(res, dict) and res.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
