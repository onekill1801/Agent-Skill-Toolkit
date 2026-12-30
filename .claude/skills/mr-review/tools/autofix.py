#!/usr/bin/env python3
"""MR autofix loop — review → fix → review again, until no blocker/major (max 3 fix rounds).
Spec: docs/design/mr-autofix-loop.md (v4). Increment 1: ledger + tick (decisions). Increment 2: the round task
(autofix_round.py). Increment 3: push + "🔧 Vòng n" note + re-review; end of loop -> MR note + FChat (✅ ⛔ ⚠️).
tick() runs as a Coordinator hook on every cycle (coordinator.load_registry).

    python autofix.py tick [--json]            # one pass: decide per MR (MR_AUTOFIX=shadow only logs)
    python autofix.py status [<project> <iid>] # ledgers

A loop starts ONLY when the MR is mine (author = the GitLab token's user) AND either I asked for the review on
FChat (request source=fchat, by_id = my FChat id) OR I put the label MR_AUTOFIX_LABEL on it (the time the label
was added is the request time: removing + re-adding it opens a new loop after a closed one). tick() is cheap (no agent): it looks at the real state
every cycle — live MR head, reviews posted at that head, the ledger — and takes ONE idempotent step.

Config (.env):
  MR_AUTOFIX                 off (default) | shadow (decide + log, no task) | on — set on ONE machine only
  MR_AUTOFIX_OWNER_FCHAT_ID  my FChat user id (default: the FChat token's owner, via /user/me)
  MR_AUTOFIX_MAX_ROUNDS      fix rounds per loop (default 3)
  MR_AUTOFIX_SINCE           ignore FChat requests older than this (epoch / ISO); default = first tick in the mode
  MR_AUTOFIX_MACHINE         runner alias of THE machine that runs the loop (e.g. ubuntu-c); other machines
                             tick nothing even with MR_AUTOFIX=on (.env is synced between machines). That
                             machine keeps claiming mr_autofix + review_mr tasks when it is not the runner.
                             Empty = whichever machine has MR_AUTOFIX=on (old behaviour).
  MR_AUTOFIX_LABEL           GitLab label that starts a loop on my MR (default: autofix; "off" = FChat only)
  MR_AUTOFIX_LABEL_POLL_SEC  how often GitLab is asked for labelled MRs (default 300)
"""

import argparse
import json
import os
import sys
import time
import uuid

import review_common as rc  # noqa: E402

SEV_BLOCKING = ("blocker", "major")
SEV_FIX = ("blocker", "major", "minor")
CLOSED = ("passed", "stopped", "needs_human", "cancelled")
KIND = "mr_autofix"
MAX_REVIEW_REQUESTS = 2          # per loop and head: a review that keeps failing goes to a human
ENTRY_KEYS = ("round", "head_sha", "review_file", "prev_file", "review_file_sha", "archive_failed")
OPEN_TASK = ("queued", "running", "paused_quota")   # a blocked round = needs a human (closes the loop)


# ----------------------------------------------------------------------------- config

def mode() -> str:
    m = (rc.config.get("MR_AUTOFIX") or "off").strip().lower()
    return m if m in ("off", "shadow", "on") else "off"


def pinned_machine() -> str:
    return (rc.config.get("MR_AUTOFIX_MACHINE") or "").strip()


def machine_ok() -> tuple:
    """(ok, why): may THIS machine run the loop? Pinned by MR_AUTOFIX_MACHINE (runner cell alias)."""
    want = pinned_machine()
    if not want:
        return True, ""
    from agent_skill_toolkit.workflows.steward import runner as R
    alias = R.my_alias()
    if alias == want:
        return True, ""
    return False, f"MR_AUTOFIX_MACHINE={want}, this machine is {alias or '(not in the runner cell)'}"


def pinned_kinds() -> tuple:
    """Store kinds this machine claims even when it is not the runner (runner.apply_hold): the loop's own
    fix rounds and the re-reviews it asks for. Only on the pinned machine, only when the loop is on."""
    if mode() != "on" or not pinned_machine():
        return ()
    ok, _ = machine_ok()
    return (KIND, "review_mr@autofix") if ok else ()   # only the reviews autofix asked for (store.claim)


def label() -> str:
    v = (rc.config.get("MR_AUTOFIX_LABEL") or "autofix").strip()
    return "" if v.lower() in ("off", "0", "false", "no") else v


def label_added_at(events, name: str) -> int:
    """Epoch of the LATEST 'add' of label `name` in GitLab resource_label_events (0 = never). Pure."""
    from datetime import datetime
    best = 0
    for e in events or []:
        lab = (e or {}).get("label") or {}
        if (e or {}).get("action") == "add" and lab.get("name") == name and e.get("created_at"):
            try:
                at = int(datetime.fromisoformat(str(e["created_at"]).replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
            best = max(best, at)
    return best


LABEL_MAX_PAGES = 20                       # 100/page: 2,000 MRs / label events — far beyond one person's MRs


def _get_all(url: str) -> list:
    """Every page of a GitLab list endpoint (per_page=100). Raises on any error (the caller keeps its cache)."""
    import gitlab_api
    out = []
    sep = "&" if "?" in url else "?"
    for page in range(1, LABEL_MAX_PAGES + 1):
        res = gitlab_api._request(f"{url}{sep}per_page=100&page={page}")
        if not isinstance(res, list):
            raise RuntimeError(f"GitLab list failed: {str(res)[:200]}")
        out += res
        if len(res) < 100:
            return out
    raise RuntimeError(f"more than {LABEL_MAX_PAGES} pages: {url}")


def _as_keys(mrs: dict) -> dict:
    return {tuple(int(x) for x in k.split("-", 1)): v for k, v in (mrs or {}).items()}


def label_requests(now: int = 0) -> dict:
    """{(project_id, iid): label-added epoch} for my OPEN MRs carrying the label, across projects. Polled at
    most every MR_AUTOFIX_LABEL_POLL_SEC (cached in temp/autofix/label_requests.json), every page read. Any
    GitLab error (HTTP or network) keeps the previous answer and waits a full poll interval: a loop must not
    start or stop because GitLab blinked."""
    name = label()
    if not name:
        return {}
    now = now or rc.now()
    path = rc.temp_dir("autofix", "label_requests.json")
    cached = _load_json(path) or {}
    old = cached.get("mrs") if cached.get("label") == name else {}
    if cached.get("label") == name and now - int(cached.get("at") or 0) < rc.cfg_int("MR_AUTOFIX_LABEL_POLL_SEC", 300):
        return _as_keys(old)
    import urllib.parse
    import gitlab_api
    base = gitlab_api.config.gitlab_base_url()
    out, error = {}, ""
    try:
        q = urllib.parse.urlencode({"scope": "created_by_me", "state": "opened", "labels": name})
        for m in _get_all(f"{base}/merge_requests?{q}"):
            pid, iid = m.get("project_id"), m.get("iid")
            if not pid or not iid:
                continue
            at = label_added_at(_get_all(
                f"{base}/projects/{int(pid)}/merge_requests/{int(iid)}/resource_label_events"), name)
            if at:
                out[f"{pid}-{iid}"] = at
    except Exception as e:  # noqa: BLE001 — HTTP / network / pagination: keep the previous answer
        out, error = dict(old or {}), f"{type(e).__name__}: {e}"[:300]
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"label": name, "at": now, "mrs": out, "error": error}, f)
    return _as_keys(out)


def max_rounds() -> int:
    return max(1, rc.cfg_int("MR_AUTOFIX_MAX_ROUNDS", 3))


_ME = {}


def my_gitlab_username() -> str:
    if "gitlab" not in _ME:
        import gitlab_api
        u = gitlab_api.current_user()
        if not isinstance(u, dict) or u.get("error") or not u.get("username"):
            raise RuntimeError(f"cannot resolve the GitLab user: {u}")
        _ME["gitlab"] = u["username"]
    return _ME["gitlab"]


def my_fchat_id() -> str:
    """The FChat user whose requests start a loop: config, else the FChat token's owner."""
    if "fchat" not in _ME:
        fid = (rc.config.get("MR_AUTOFIX_OWNER_FCHAT_ID") or "").strip()
        if not fid:
            # a subprocess: tchat-automation has its own `config` module (an import here would get ours)
            import subprocess
            auth = os.path.normpath(os.path.join(rc.tools_dir(), "..", "..", "tchat-automation", "tools", "auth.py"))
            p = subprocess.run([sys.executable, auth, "whoami"], capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace")
            try:
                me = json.loads(p.stdout[p.stdout.index("{"):]) if p.returncode == 0 else {}
            except ValueError:
                me = {}
            me = me.get("data", me) if isinstance(me, dict) else {}
            fid = str(me.get("id") or "")
        if not fid:
            raise RuntimeError("cannot resolve my FChat id (set MR_AUTOFIX_OWNER_FCHAT_ID)")
        _ME["fchat"] = fid
    return _ME["fchat"]


def enabled_since() -> int:
    """Requests older than this never start a loop (an old "review MR" message must not wake up when the
    feature is switched on): MR_AUTOFIX_SINCE (epoch seconds or ISO-8601), else the first tick in this mode
    (persisted per mode)."""
    raw = (rc.config.get("MR_AUTOFIX_SINCE") or "").strip()
    if raw:
        if raw.isdigit():
            return int(raw)
        from datetime import datetime
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    path = rc.temp_dir("autofix", f"enabled_since.{mode()}")
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        now = rc.now()
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(now))
        return now


# ----------------------------------------------------------------------------- ledger

def ledger_path(pid, iid) -> str:
    return rc.reviews_dir(str(pid), "autofix" if mode() != "shadow" else "autofix-shadow", f"{iid}.json")


def load_ledger(pid, iid) -> dict:
    try:
        with open(ledger_path(pid, iid), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_ledger(pid, iid, ledger: dict) -> dict:
    path = ledger_path(pid, iid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ledger = {**ledger, "updated": rc.now()}
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return ledger


def ledger_lock(pid, iid):
    return rc.file_lock(f"autofix-{pid}-{iid}")


# ----------------------------------------------------------------------------- reading a posted review

def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


def posted_at_head(job: dict, head: str) -> dict:
    """The posted_rounds entry of `head` (latest wins), or {}."""
    best = {}
    for e in job.get("posted_rounds") or []:
        if isinstance(e, dict) and e.get("status") == "posted" and e.get("head_sha") == head:
            if int(e.get("posted_at") or 0) >= int(best.get("posted_at") or 0):
                best = e
    return best


def open_findings(entry: dict) -> dict:
    """What is still open after the posted review `entry`:
    {"items": [{id, severity, file, line, title, body, carried}], "blocking": n, "error": ""}.
    New findings come from the archived review.json; carried ones (not_fixed / disputed) from its prev.json."""
    if entry.get("archive_failed"):
        return {"items": [], "blocking": 0, "error": "the posted review was not archived (archive_failed)"}
    want = entry.get("review_file_sha")
    if want:
        import review_rounds
        if review_rounds.file_sha(entry.get("review_file") or "") != want:
            return {"items": [], "blocking": 0, "error": "posted review file changed since it was posted"}
    review = _load_json(entry.get("review_file") or "")
    if not isinstance(review, dict):
        return {"items": [], "blocking": 0, "error": f"posted review file missing: {entry.get('review_file')}"}
    items, k = [], 0
    for f in review.get("findings") or []:
        if isinstance(f, dict):
            k += 1                             # same numbering as review_rounds.open_items: R<round>.<k>
            items.append({"id": f"R{entry.get('round', '?')}.{k}", "severity": f.get("severity"),
                          "file": f.get("file"), "line": f.get("line"), "title": f.get("title"),
                          "body": f.get("body"), "suggestion": f.get("suggestion"), "carried": False})
    pfs = [pf for pf in review.get("previous_findings") or [] if isinstance(pf, dict)]
    if pfs:
        prev = _load_json(entry.get("prev_file") or "")
        if not isinstance(prev, dict):
            return {"items": items, "blocking": 0,
                    "error": f"previous round history missing: {entry.get('prev_file')}"}
        import review_rounds
        opened = {it.get("id"): it for it in prev.get("open") or [] if isinstance(it, dict)}
        for pf in pfs:
            if pf.get("status") in review_rounds.CARRY:
                it = opened.get(pf.get("id"))
                if not it or it.get("history_gap"):
                    return {"items": items, "blocking": 0,
                            "error": f"carried finding {pf.get('id')} not in the previous round's history"}
                items.append({"id": it.get("id"), "severity": it.get("severity"), "file": it.get("file"),
                              "line": it.get("line"), "title": it.get("title"), "body": it.get("body"),
                              "carried": pf.get("status"), "note": pf.get("note")})
    return {"items": items, "blocking": sum(1 for it in items if it.get("severity") in SEV_BLOCKING), "error": ""}


def my_request_at(job: dict, fchat_id: str) -> int:
    """Time of my latest FChat review request on this job (0 = none)."""
    ats = [int(r.get("at") or 0) for r in job.get("requests") or []
           if isinstance(r, dict) and (r.get("source") or "") == "fchat" and str(r.get("by_id") or "") == fchat_id]
    return max(ats or [0])


# ----------------------------------------------------------------------------- the decision (pure)

def decide(ledger: dict, job: dict, mr: dict, request_at: int, open_task: bool, findings_of=open_findings,
           now: int = 0, max_n: int = 3, review_pending: bool = False, retry_s: int = 600) -> tuple:
    """One step for one MR. Returns (new_ledger, action) — action is a dict {"do": ...}:
      none · start · cancel · wait_task · moved · enqueue_review · start_round · passed · stopped · needs_human
    Pure: reads only its arguments (findings_of reads the archived review files)."""
    now = now or rc.now()
    led = dict(ledger or {})
    head = (mr.get("diff_refs") or {}).get("head_sha") or mr.get("sha") or ""
    state = mr.get("state")

    # (re)start: a NEWER request of mine than the one the ledger knows about
    if request_at and request_at > int(led.get("request_at") or 0):
        if not led or led.get("status") in CLOSED:
            if state != "opened":
                return led, {"do": "none", "why": f"MR is {state}"}
            led = {"loop_id": uuid.uuid4().hex[:8], "status": "running", "started_at": now,
                   "request_at": request_at, "rounds_used": 0, "waiting_head": head, "rounds": [],
                   "project_id": job.get("project_id"), "iid": job.get("iid"),
                   "web_url": job.get("web_url"), "title": job.get("title")}
            return led, {"do": "start", "head": head}
        led["request_at"] = request_at        # asked again while running: same loop
    if led.get("status") != "running":
        return led, {"do": "none"}

    if state != "opened":
        led.update(status="cancelled", reason=f"MR {state}", closed_at=now)
        return led, {"do": "cancel", "why": f"MR {state}"}
    if open_task:
        return led, {"do": "wait_task"}
    if head != led.get("waiting_head"):
        led["waiting_head"] = head            # a human push, or the bot's own push: review THIS head
        return led, {"do": "moved", "head": head}

    entry = posted_at_head(job, head)
    if not entry:
        # any posted review AT this head is the answer (same code -> same review; review_queue suppresses a
        # re-review of the same head). Bounded: a review that keeps failing must not be re-requested forever
        if review_pending:                      # a review is queued / running: its result is coming
            return led, {"do": "wait_review"}
        asked = dict(led.get("review_requests") or {})
        last_at = dict(led.get("review_requested_at") or {})
        if asked.get(head) and now - int(last_at.get(head) or 0) < retry_s:
            return led, {"do": "wait_review"}
        if asked.get(head, 0) >= MAX_REVIEW_REQUESTS:
            led.update(status="needs_human", closed_at=now,
                       reason=f"no review posted at {head[:8]} after {asked[head]} requests")
            return led, {"do": "needs_human", "why": led["reason"]}
        asked[head] = asked.get(head, 0) + 1
        last_at[head] = now
        led["review_requests"], led["review_requested_at"] = asked, last_at
        return led, {"do": "enqueue_review", "head": head, "attempt": asked[head]}
    last = (led.get("rounds") or [{}])[-1]
    if last.get("reviewed_head") == head:
        # the last round started from THIS head and ended without moving it (no push / failed task): the
        # review here is the same input — fixing it again would loop on identical work
        led.update(status="needs_human", closed_at=now,
                   reason=f"round {last.get('n')} ended without a new commit on {head[:8]}")
        return led, {"do": "needs_human", "why": led["reason"]}
    found = findings_of(entry)
    if found.get("error"):
        led.update(status="needs_human", reason=found["error"], closed_at=now)
        return led, {"do": "needs_human", "why": found["error"]}
    used = int(led.get("rounds_used") or 0)
    if not found["blocking"]:
        led.update(status="passed", closed_at=now, reason=f"no blocker/major at {head[:8]}")
        return led, {"do": "passed", "rounds": used, "head": head}
    if used >= max_n:
        led.update(status="stopped", closed_at=now,
                   reason=f"{found['blocking']} blocker/major still open after {used} rounds")
        return led, {"do": "stopped", "rounds": used, "open": [it for it in found["items"]
                                                             if it.get("severity") in SEV_BLOCKING]}
    n = used + 1
    led["rounds_used"] = n                     # consumed BEFORE the task exists: never a 4th round
    led["rounds"] = list(led.get("rounds") or []) + [{
        "n": n, "reviewed_head": head, "review_file": entry.get("review_file"),
        "prev_file": entry.get("prev_file"), "entry": {k: entry[k] for k in ENTRY_KEYS if k in entry},
        "task_ref": task_ref(led, job, n), "at": now}]
    return led, {"do": "start_round", "n": n, "head": head, "blocking": found["blocking"],
                 "items": len([it for it in found["items"] if it.get("severity") in SEV_FIX])}


def task_ref(led: dict, job: dict, n: int) -> str:
    return f"autofix:{job.get('project_id')}-{job.get('iid')}:{led.get('loop_id')}:{n}"


# ----------------------------------------------------------------------------- tick

def _task_by_ref(st, ref: str):
    row = st.db.execute("select id, status, last_error from tasks where kind=? and ref=? order by created desc limit 1",
                        (KIND, ref)).fetchone()
    return {"id": row[0], "status": row[1], "error": row[2]} if row else None


def review_claimable(store, job: dict) -> bool:
    """Can THIS machine's store run the review the job is waiting for? Under a runner hold the pinned machine
    claims only `review_mr@autofix`: a review queued earlier by another source (mr_watch, FChat…) would never
    run here, so it does not count as pending — the loop asks for its own review (bounded by
    MAX_REVIEW_REQUESTS, then needs_human) instead of waiting forever."""
    if store is None:
        return True
    hold = store.runner_hold()
    if hold is None:
        return True
    rows = store.db.execute(
        "select coalesce(json_extract(data,'$.intake.source'),''), status from tasks where kind='review_mr' "
        "and ref=? and status in ('queued','running','paused_quota','blocked')", (job.get("id"),)).fetchall()
    if not rows:
        return True                            # no task: the job state alone decides (as before)
    # a BLOCKED review (e.g. waiting for a human approval) is never claimed: not pending for the loop either —
    # the loop asks again (bounded by MAX_REVIEW_REQUESTS) and ends in needs_human instead of waiting forever
    return any(r[1] != "blocked" and (f"review_mr@{r[0]}" in hold or "review_mr" in hold) for r in rows)


def mr_head(mr: dict) -> str:
    return (mr.get("diff_refs") or {}).get("head_sha") or mr.get("sha") or ""


def execute(store, led: dict, job: dict, action: dict) -> dict:
    """Carry out an action in MR_AUTOFIX=on (the ledger is already saved: a crash after this point is
    recovered by the next tick). Returns what was done."""
    pid, iid = job.get("project_id"), job.get("iid")
    if action["do"] == "start_round":
        r = next(x for x in led["rounds"] if x["n"] == action["n"])
        t = store.add(KIND, r["task_ref"], title=f"autofix r{r['n']} {job.get('project_path') or pid}!{iid}",
                      data={"project_id": pid, "iid": iid, "loop_id": led.get("loop_id"), "n": r["n"],
                            "reviewed_head": r["reviewed_head"], "entry": r.get("entry") or {
                                "review_file": r.get("review_file"), "prev_file": r.get("prev_file")}},
                      resource=f"mr:{pid}-{iid}", max_attempts=2)
        return {"task": t["id"]}
    if action["do"] == "enqueue_review":
        import review_flow
        try:
            res = review_flow.enqueue(pid, iid, source="autofix", requester="autofix")
        except (ValueError, RuntimeError, PermissionError) as e:
            return {"enqueue_error": str(e)[:200]}
        out = {"review_task": res.get("task_id"), "same_head": bool(res.get("same_head"))}
        if res.get("task_duplicate") and res.get("task_id") and not review_claimable(store, job) \
                and (store.get(res["task_id"]) or {}).get("status") != "blocked":
            # the job's open review came from another source and this (pinned) machine may not claim it:
            # take it over, else the loop would wait for a review that never runs here
            out["taken_over"] = store.retag_source(res["task_id"], "autofix", by="autofix")
        return out
    return {}


def _log_shadow(rec: dict) -> None:
    path = rc.temp_dir("autofix", "shadow.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": rc.now(), **rec}, ensure_ascii=False) + "\n")


def tick(store=None) -> dict:
    """One pass over the review jobs. off → nothing; shadow → decide + ledger (autofix-shadow/) + log."""
    m = mode()
    if m == "off":
        return {"mode": m, "actions": []}
    ok, why = machine_ok()
    if not ok:
        return {"mode": m, "actions": [], "skipped": why}
    if m == "on" and store is None:
        from agent_skill_toolkit.core import store as store_mod
        with store_mod.Store() as st:
            return tick(st)
    me = my_gitlab_username()
    try:
        fid = my_fchat_id()
    except Exception:  # noqa: BLE001 — no FChat / lookup timed out: label-started loops still run
        fid = ""
    since = enabled_since()
    out = []
    try:
        labelled = label_requests()
    except Exception as e:  # noqa: BLE001 — label trigger unavailable: FChat requests still work
        labelled = {}
        out.append({"label_error": f"{type(e).__name__}: {e}"[:200]})
    known = {(int(j.get("project_id") or 0), int(j.get("iid") or 0)) for j in rc.all_jobs()}
    for (lpid, liid), at in sorted(labelled.items()):
        if at >= since and (lpid, liid) not in known and m == "on":
            # a labelled MR with no review job yet: its first review (the loop starts on the next tick)
            try:
                import review_flow
                res = review_flow.enqueue(lpid, liid, source="autofix", requester="autofix-label")
                out.append({"job": res.get("job_id"), "do": "label_enqueue", "review_task": res.get("task_id")})
            except Exception as e:  # noqa: BLE001
                out.append({"job": f"{lpid}-{liid}", "do": "label_enqueue", "error": str(e)[:200]})

    def request_at(job):
        r = my_request_at(job, fid)
        r = max(r, int(labelled.get((int(job.get("project_id") or 0), int(job.get("iid") or 0))) or 0))
        return r if r >= since else 0            # asked before the feature was on: not a loop

    for job in rc.all_jobs():
        pid, iid = job.get("project_id"), job.get("iid")
        if not pid or not iid or (job.get("author") or "") != me:
            continue
        req = request_at(job)
        led = load_ledger(pid, iid)
        if not req and led.get("status") != "running":
            continue
        with ledger_lock(pid, iid):
            led = load_ledger(pid, iid)
            req = request_at(job)
            if not req and led.get("status") != "running":
                continue
            try:
                mr = rc.gitlab_mr(pid, iid)
            except Exception as e:  # noqa: BLE001 — GitLab unreachable: next tick
                out.append({"job": job.get("id"), "error": str(e)[:200]})
                continue
            open_task, t = False, None
            if led.get("status") == "running" and led.get("rounds") and store is not None:
                t = _task_by_ref(store, led["rounds"][-1]["task_ref"])
                open_task = bool(t and t["status"] in OPEN_TASK)
                if t and t["status"] == "blocked":
                    led.update(status="needs_human", closed_at=rc.now(),
                               reason=f"round {led['rounds'][-1].get('n')}: {(t.get('error') or 'blocked')[:300]}")
                    save_ledger(pid, iid, led)
                    rec = {"job": job.get("id"), "loop": led.get("loop_id"), "do": "needs_human", "why": led["reason"]}
                    out.append(rec)
                    continue
                if not t and m == "on" and mr_head(mr) == led["rounds"][-1].get("reviewed_head"):
                    # round reserved, task never created (crash between the two writes): create it now
                    out.append({"job": job.get("id"), **execute(store, led, job, {"do": "start_round",
                                                                                  "n": led["rounds"][-1]["n"]})})
                    continue
            pending = job.get("status") in ("queued", "running", "stale") and review_claimable(store, job)
            new, action = decide(led, job, mr, req, open_task, max_n=max_rounds(), review_pending=pending,
                                 retry_s=rc.cfg_int("MR_AUTOFIX_REVIEW_RETRY_SEC", 600))
            r = my_request(job, fid)
            if r and new.get("status") == "running":
                # the job's requests are replaced when the head moves (the bot's own push included): keep
                # WHERE to tell me in the ledger
                new["notify"] = {k: r.get(k) for k in ("group", "group_type", "by", "by_id", "at")}
            if action["do"] in ("none", "wait_task", "wait_review"):
                continue
            save_ledger(pid, iid, new)
            rec = {"job": job.get("id"), "loop": new.get("loop_id"), **action}
            out.append(rec)
            if m == "shadow":
                _log_shadow(rec)
            else:
                rec.update(execute(store, new, job, action))
    if m == "on":                       # outside every ledger lock: finish() takes it again
        jobs = {j.get("id"): j for j in rc.all_jobs()}
        for rec in out:
            if rec.get("do") in END_ACTIONS and rec.get("job") in jobs:
                rec.update(finish(jobs[rec["job"]], rec))
    return {"mode": m, "actions": out}


# ----------------------------------------------------------------------------- end of a loop: MR note + FChat (§6)

END_ACTIONS = ("passed", "stopped", "needs_human")


def end_marker(iid, loop_id) -> str:
    return f"<!-- ai-autofix:{iid}:{loop_id}:end -->"


def end_text(led: dict, action: dict, web_url: str = "") -> tuple:
    """(MR note, FChat text) for the end of a loop, or (None, None) when nothing is worth saying (a loop that
    passed without any fix round: the review notice already told everything). Pure."""
    do, used = action.get("do"), int(led.get("rounds_used") or 0)
    ref = f"{led.get('title') or ''}".strip()
    mr = f"!{led.get('iid')}"
    if do == "passed":
        if used < 1:
            return None, None
        head = str(action.get("head") or led.get("waiting_head") or "")[:8]
        note = f"### ✅ Autofix xong sau {used} vòng\n\nReview ở `{head}` không còn blocker/major."
        chat = f"✅ Autofix {mr} xong sau {used} vòng: hết blocker/major. {web_url}"
    elif do == "stopped":
        rows = [f"- **{it.get('severity')}** {it.get('id')} `{it.get('file')}:{it.get('line')}` "
                f"{' '.join(str(it.get('title') or '').split())[:200]}" for it in action.get("open") or []]
        note = "\n".join([f"### ⛔ Autofix dừng sau {used} vòng — còn blocker/major", "", *rows, "",
                          "Cần người xử lý tiếp (nhắn review lại sau khi sửa để mở vòng mới)."])
        chat = f"⛔ Autofix {mr} dừng sau {used} vòng, còn {len(rows)} blocker/major — cần bạn xem. {web_url}"
    else:
        why = " ".join(str(action.get("why") or led.get("reason") or "").split())[:500]
        note = f"### ⚠️ Autofix dừng — cần người xem\n\nLý do: {why}\n\nĐã dùng {used} vòng sửa."
        chat = f"⚠️ Autofix {mr} dừng, cần bạn xem: {why[:200]} {web_url}"
    if ref:
        chat = chat.replace(mr, f"{mr} ({ref[:80]})", 1)
    return note + "\n\n" + end_marker(led.get("iid"), led.get("loop_id")), chat


def my_request(job: dict, fchat_id: str) -> dict:
    """My latest FChat request on the job (group + me): where the loop's notices go."""
    rs = [r for r in job.get("requests") or [] if isinstance(r, dict) and r.get("source") == "fchat"
          and str(r.get("by_id") or "") == fchat_id and r.get("group")]
    return max(rs, key=lambda r: int(r.get("at") or 0)) if rs else {}


def finish(job: dict, action: dict) -> dict:
    """MR note + FChat for a loop that just closed. Best effort: a failure is logged in the ledger, the loop
    stays closed (a duplicate notice is acceptable, a lost one is only a missing message)."""
    pid, iid = job.get("project_id"), job.get("iid")
    led = load_ledger(pid, iid)
    if led.get("notified"):
        return {"notified": "already"}
    note, chat = end_text(led, action, job.get("web_url") or "")
    if note is None:
        return {"notified": "nothing to say"}
    out = {}
    try:
        import autofix_round
        out["note"] = autofix_round.post_note(pid, iid, note, end_marker(iid, led.get("loop_id")))
    except Exception as e:  # noqa: BLE001
        out["note_error"] = f"{type(e).__name__}: {e}"[:300]
    r = led.get("notify") or my_request(job, my_fchat_id())
    if r and (rc.config.get("MR_AUTOFIX_NOTIFY") or "on").lower() not in ("off", "0", "false", "no"):
        try:
            import review_post
            state, err = review_post._send_one(r, chat)
            out["fchat"] = state if not err else f"{state}: {err}"
        except Exception as e:  # noqa: BLE001
            out["fchat"] = f"error: {type(e).__name__}: {e}"[:300]
    with ledger_lock(pid, iid):
        cur = load_ledger(pid, iid)
        if cur.get("loop_id") == led.get("loop_id"):
            save_ledger(pid, iid, {**cur, "notified": {"at": rc.now(), **out}})
    return {"notified": out}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autofix.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    p = sub.add_parser("status")
    p.add_argument("project", nargs="?")
    p.add_argument("iid", nargs="?", type=int)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "tick":
            out = tick()
        else:
            root = os.path.join(rc.reviews_dir())
            out = []
            for pid in sorted(os.listdir(root)) if os.path.isdir(root) else []:
                d = os.path.join(root, pid, "autofix" if mode() != "shadow" else "autofix-shadow")
                for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
                    if f.endswith(".json") and (not a.iid or f == f"{a.iid}.json"):
                        out.append(_load_json(os.path.join(d, f)))
    except (RuntimeError, ValueError) as e:
        out = {"error": True, "message": str(e)}
    return rc.pc.emit(out)


if __name__ == "__main__":
    sys.exit(main())
