#!/usr/bin/env python3
"""S2 — lát dọc dev của steward (docs/design/repo-steward.md §9, §16): việc trong sổ bạn bấm [Làm]
(trạng thái `planned` do NGƯỜI đặt) -> agent phân tích (chỉ đọc) -> code + unit test trong worktree riêng ->
thang kiểm (nếu repo có verify.ladder) -> push nhánh -> MR **Draft** vào nhánh mặc định -> xếp review (②)
-> luật merge §6 ở chế độ **shadow** (chỉ ghi "lẽ ra merge / vì sao không", không merge).

    python steward.py work [--once] [--interval 60]     # reconcile + chạy task steward_* (+ verify của nó)
    python steward.py reconcile                         # chỉ: [Làm] mới -> task; task lỗi/kẹt -> needs_human + báo
    python steward.py start <item>                      # [NGƯỜI] = bấm [Làm] ở terminal (planned + xếp task)
    python steward.py status [--json]                   # task steward_* đang mở / gần đây
    python steward.py off | on                          # công tắc (§8.7): off = không nhận việc mới, bước kế tiếp dừng
    python steward.py install-timer [--dry-run] | uninstall-timer   # [WRITE máy] 5 phút/lần `work --once`

Chỉ chạy trên MÁY GHI của sổ (ghi trạng thái + ngân sách). Token GitLab: STEWARD_GITLAB_TOKEN, thiếu thì
GITLAB_PRIVATE_TOKEN. Báo tin: steward_notify (Telegram của bạn).
"""

import argparse
import base64
import json
import os
import platform
import re
import runpy
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import human  # noqa: E402
from agent_skill_toolkit.core import paths  # noqa: E402
from agent_skill_toolkit.core import store as store_mod  # noqa: E402
from agent_skill_toolkit.workflows import engine as E  # noqa: E402
from agent_skill_toolkit.workflows.execution import agent_call  # noqa: E402
from agent_skill_toolkit.workflows.execution import handoff  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import work as W  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)
import steward_notify as N  # noqa: E402

UNIT = "agentkit-steward"
KINDS = (W.KIND_FIX, W.KIND_DELIVER)
ROLE = "implement"


# ---------------------------------------------------------------- small seams (tests patch these)
def _cfg(key: str) -> str:
    import config
    return config.get(key) or ""


def gitlab_token() -> str:
    return _cfg("STEWARD_GITLAB_TOKEN") or _cfg("GITLAB_PRIVATE_TOKEN")


def project_entry(name: str) -> dict:
    import project_config as P
    e = P.load(name)
    return {**e, "_clone": P.clone_path(e)}


def gl():
    import gitlab_api
    return gitlab_api


def agent(ctx, prompt: str, cwd: str, read_only: bool, timeout: int) -> str:
    return agent_call.run(ctx, ROLE, prompt, cwd=cwd, timeout=timeout, read_only=read_only)


def git(repo: str, *args, env=None, timeout: int = 300, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                       env=env or dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def _auth(repo: str) -> tuple:
    """(env, clean URL): remote URL without userinfo + the steward token as a header via GIT_CONFIG_* (the
    token never appears on a command line; stale credentials in the remote URL are not used)."""
    url = git(repo, "remote", "get-url", "origin")
    token = gitlab_token()
    parts = urllib.parse.urlsplit(url)
    if not token or parts.scheme not in ("http", "https"):
        return None, "origin"
    clean = urllib.parse.urlunsplit((parts.scheme, parts.hostname + (f":{parts.port}" if parts.port else ""),
                                     parts.path, "", ""))
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
               GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return env, clean


def submit(op: str, **fields) -> dict:
    try:
        return L.submit(L.new_op(op, W.BY, **fields))
    except (L.LedgerError, RuntimeError) as e:
        return {"error": str(e)}


def note(item_id: str, text: str) -> dict:
    return submit("note", item_id=item_id, text=text[:4000])


def move(item_id: str, to: str, reason: str) -> dict:
    with L.Ledger(read_only=True) as lg:
        cur = (lg.get(item_id) or {}).get("status")
    if cur == to:
        return {"same": True}
    return submit("status", item_id=item_id, to=to, reason=reason[:900])


def _off(st) -> bool:
    return st.get_setting(W.OFF_KEY) is not None


def _check_on(ctx):
    if _off(ctx.store):
        raise E.NeedsHuman("steward off — `steward.py on` để chạy tiếp")


def _item(item_id: str) -> tuple:
    with L.Ledger(read_only=True) as lg:
        return lg.get(item_id), lg.events(item_id, limit=60)


def _need_human(ctx, item: dict, why: str):
    move(item["id"], "needs_human", why)
    N.send(W.work_text(item, "needs_human", why), key=f"work:{item['id']}:nh:{W.digest(why)}")
    raise E.NeedsHuman(why)


# ---------------------------------------------------------------- steward_fix steps
def step_claim(ctx) -> dict:
    _check_on(ctx)
    iid = ctx.data["item_id"]
    item, _ev = _item(iid)
    if not item:
        raise E.NeedsHuman(f"không còn việc {iid} trong sổ")
    if item["status"] not in ("planned", "coding"):
        raise E.NeedsHuman(f"{iid} đang {item['status']} — chỉ làm việc bạn đã bấm [Làm] (planned)")
    with L.Ledger() as lg:                      # writer only: the budget is counted BEFORE the work
        try:
            b = lg.consume(iid, "fix_attempts", W.BY)
        except L.NotWriter as e:
            raise E.NeedsHuman(f"máy này không phải máy ghi sổ — chạy steward trên máy ghi ({e})")
        except L.BudgetExhausted as e:
            N.send(W.work_text(item, "needs_human", f"hết ngân sách sửa: {e}"), key=f"work:{iid}:budget")
            raise E.NeedsHuman(f"hết ngân sách: {e}")
    if item["status"] == "planned":
        move(iid, "coding", f"steward task {ctx.task['id']} ({socket.gethostname()})")
    return {"item": {k: item[k] for k in ("id", "project", "kind", "title", "severity", "env")}, "budget": b}


def step_worktree(ctx) -> dict:
    _check_on(ctx)
    item = ctx.outputs["claim"]["item"]
    e = project_entry(item["project"])
    clone, base = e.get("_clone"), e.get("default_branch") or "develop"
    if not clone or not os.path.isdir(os.path.join(clone, ".git")) or not e.get("gitlab_project_id"):
        _need_human(ctx, item, f"project {item['project']} thiếu clone_dir / gitlab_project_id trong registry")
    env, src = _auth(clone)
    git(clone, "fetch", "-q", "--no-recurse-submodules", src, f"+refs/heads/{base}:refs/remotes/origin/{base}",
        env=env, timeout=600)
    branch = W.branch_name(item)
    proj, name = W.worktree_rel(item)
    wt = os.path.join(paths.work_dir(), "wt", proj, name)
    if not os.path.isdir(wt):
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        exists = git(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        if exists:
            git(clone, "worktree", "add", wt, branch)
        else:
            git(clone, "worktree", "add", "-b", branch, wt, f"origin/{base}")
    if git(wt, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        _need_human(ctx, item, f"worktree {wt} không ở nhánh {branch}")
    base_sha = git(wt, "merge-base", "HEAD", f"origin/{base}")
    submit("set", item_id=item["id"], fields={"branch": branch})
    return {"wt": wt, "branch": branch, "base": base, "base_sha": base_sha, "clone": clone,
            "gitlab_project_id": e["gitlab_project_id"]}


def step_analyze(ctx) -> dict:
    _check_on(ctx)
    item = ctx.outputs["claim"]["item"]
    w = ctx.outputs["worktree"]
    full, events = _item(item["id"])
    from agent_skill_toolkit.workflows.steward import learn
    lessons = learn.recall(item["project"], full.get("title", item["title"]))
    text = agent(ctx, W.analyze_prompt({**item, **{"title": full.get("title", item["title"])}}, events, w["base"],
                                       lessons),
                 w["wt"], read_only=True, timeout=int(ctx.data.get("analyze_timeout") or 1500))
    a = W.parse_analysis(text)
    handoff.write(ctx.task["id"], {"analysis": json.dumps(a, ensure_ascii=False, indent=2)})
    note(item["id"], "Phân tích (agent): " + (a.get("root_cause") or a.get("not_fixable_reason") or "")[:1500])
    if not a["fixable"]:
        _need_human(ctx, item, "agent: không sửa bằng code được — " + str(a.get("not_fixable_reason"))[:600])
    return a


def step_code(ctx) -> dict:
    _check_on(ctx)
    item = ctx.outputs["claim"]["item"]
    w = ctx.outputs["worktree"]
    a = ctx.outputs["analyze"]
    text = agent(ctx, W.code_prompt(item, a, w["branch"], w["base"]), w["wt"], read_only=False,
                 timeout=int(ctx.data.get("code_timeout") or 5400))
    res = W.last_json(text)
    if git(w["wt"], "status", "--porcelain"):              # the agent left changes: keep them, as a commit
        git(w["wt"], "add", "-A")
        git(w["wt"], "commit", "-q", "-m", f"fix: wip ({item['id']})")
    n = int(git(w["wt"], "rev-list", "--count", f"{w['base_sha']}..HEAD") or 0)
    if not n:
        _need_human(ctx, item, "agent không tạo thay đổi nào — " + str(res.get("left") or res.get("summary") or "")[:400])
    files = [f for f in git(w["wt"], "diff", "--name-only", f"{w['base_sha']}..HEAD").splitlines() if f]
    head = git(w["wt"], "rev-parse", "HEAD")
    note(item["id"], f"Code xong {n} commit, {len(files)} file, head {head[:10]} — "
                     f"{str(res.get('summary') or '')[:600]} · test agent: {res.get('tests_passed')}")
    return {"sha": head, "commits": n, "files": files[:200], "summary": str(res.get("summary") or "")[:2000],
            "tests_run": res.get("tests_run") or [], "tests_passed": res.get("tests_passed")}


def _verify_mod():
    sys.path.insert(0, os.path.join(_HERE, "..", "..", "auto-dev", "tools"))
    import verify
    return verify


def policy_spec(project: str, wt: str, base: str) -> str:
    """'' when the repo's own .agent/project.yml (at the base ref) has a verify.ladder — it wins; else the
    toolkit's trusted file work/policy/<project>.verify.yml when present; else '' (verify.start then fails
    with 'no verify.ladder' and the MR says "chưa kiểm")."""
    try:
        txt = git(wt, "show", f"origin/{base}:.agent/project.yml", check=False)
        if re.search(r"(?m)^verify:\s*$", txt) and re.search(r"(?m)^\s+ladder:\s*$", txt):
            return ""
    except Exception:  # noqa: BLE001
        pass
    p = os.path.join(paths.work_dir(), "policy", f"{project}.verify.yml")
    return p if os.path.isfile(p) else ""


def step_handoff(ctx) -> dict:
    """Queue the verify ladder (when the repo declares one) and the delivery that depends on it."""
    item = ctx.outputs["claim"]["item"]
    w = ctx.outputs["worktree"]
    c = ctx.outputs["code"]
    vtask, vnote = "", ""
    try:
        v = _verify_mod()
        vtask = v.start(w["wt"], f"origin/{w['base']}", policy_spec(item["project"], w["wt"], w["base"]),
                        ROLE, False)["task_id"]
    except Exception as e:  # noqa: BLE001 — no ladder / bad spec: delivery says "chưa kiểm", never "xanh"
        vnote = f"{type(e).__name__}: {e}"[:300]
    data = {"item_id": item["id"], "project": item["project"], "wt": w["wt"], "branch": w["branch"],
            "base": w["base"], "base_sha": w["base_sha"], "sha": c["sha"], "verify_task": vtask,
            "verify_note": vnote, "gitlab_project_id": w["gitlab_project_id"], "fix_task": ctx.task["id"]}
    with store_mod.Store() as st:
        t = st.add(W.KIND_DELIVER, f"{item['id']}@{c['sha'][:12]}", title=f"steward MR {item['id']}",
                   data=data, resource=f"steward:{item['id']}", depends_on=[vtask] if vtask else (),
                   parent=ctx.task["id"])
    return {"deliver_task": t["id"], "verify_task": vtask, "verify_note": vnote}


FIX_STEPS = [("claim", step_claim), ("worktree", step_worktree), ("analyze", step_analyze),
             ("code", step_code), ("handoff", step_handoff)]


# ---------------------------------------------------------------- steward_deliver steps
def _verify_state(st, d: dict) -> str:
    if not d.get("verify_task"):
        return "none"
    t = st.get(d["verify_task"]) or {}
    return {"done": "passed", "failed": "failed", "blocked": "failed", "cancelled": "failed"}.get(
        t.get("status"), "running")


def _ditem(ctx) -> dict:
    item, _ = _item(ctx.data["item_id"])
    if not item:
        raise E.NeedsHuman(f"không còn việc {ctx.data['item_id']} trong sổ")
    return item


def step_push(ctx) -> dict:
    _check_on(ctx)
    d = ctx.data
    item = _ditem(ctx)
    head = git(d["wt"], "rev-parse", "HEAD")
    if head != d["sha"]:                          # the verify fixer may have added commits: deliver those
        d = dict(d, sha=head)
    env, dst = _auth(d["wt"])
    git(d["wt"], "push", "-q", dst, f"HEAD:refs/heads/{d['branch']}", env=env, timeout=600)
    return {"sha": head, "verify": _verify_state(ctx.store, d), "item_status": item["status"]}


def _mr_description(item: dict, d: dict, a: dict, c: dict, verify: str) -> str:
    plan = "\n".join(f"- {p}" for p in (a.get("plan") or [])) or "-"
    tests = "\n".join(f"- {t}" for t in (c.get("tests_run") or [])) or "-"
    vt = {"passed": "đạt (thang kiểm của repo)", "none": "**chưa kiểm** — repo chưa có `verify.ladder` "
          f"({d.get('verify_note') or ''})", "failed": "**đỏ**"}.get(verify, verify)
    return (f"Việc steward `{item['id']}` ({item['severity']}, {item.get('env') or '-'}): {item['title']}\n\n"
            f"### Nguyên nhân\n{a.get('root_cause') or '-'}\n\n### Thay đổi\n{plan}\n\n"
            f"### Test\nAgent chạy:\n{tests}\n\nThang kiểm: {vt}\n\n"
            f"---\nMR do steward tạo tự động (S2): để **Draft**, không tự merge — luật merge §6 chỉ chạy shadow.")


def step_mr(ctx) -> dict:
    _check_on(ctx)
    d = ctx.data
    item = _ditem(ctx)
    cps = {cp["step"]: cp["data"] for cp in ctx.store.checkpoints(d["fix_task"], valid_only=True)}
    a, c = cps.get("analyze") or {}, cps.get("code") or {}
    push = ctx.outputs["push"]
    api = gl()
    with api.project_scope(d["gitlab_project_id"]), api.token_scope(gitlab_token()):
        cur = api.open_mrs_from(d["branch"])
        if cur:
            mr = cur[0]
        else:
            with L.Ledger() as lg:
                try:
                    lg.consume(item["id"], "mrs_opened", W.BY)
                except L.BudgetExhausted as e:
                    raise E.NeedsHuman(f"hết ngân sách mở MR: {e}")
            title = f"Draft: {'Feat' if item['kind'] == 'feature' else 'Fix'}: {item['title']}"[:250]
            mr = api.create_merge_request(d["branch"], title, d["base"],
                                          _mr_description(item, d, a, c, push["verify"]))
            if mr.get("error"):
                raise RuntimeError(f"tạo MR lỗi {mr.get('status')}: {str(mr.get('message'))[:300]}")
    ref = {"iid": mr["iid"], "url": mr.get("web_url"), "branch": d["branch"], "sha": push["sha"],
           "project_id": d["gitlab_project_id"]}
    old = [m for m in (item["data"].get("mrs") or []) if m.get("iid") != mr["iid"]]
    submit("set", item_id=item["id"], fields={"mrs": old + [ref]})
    if item["status"] == "coding":
        move(item["id"], "in_review", f"MR !{mr['iid']}")
    N.send(W.work_text(item, "mr", f"!{mr['iid']} · thang kiểm: {push['verify']}", mr.get("web_url") or ""),
           key=f"work:{item['id']}:mr:{mr['iid']}")
    return {"iid": mr["iid"], "url": mr.get("web_url"), "created": not cur}


def step_review(ctx) -> dict:
    _check_on(ctx)
    sys.path.insert(0, os.path.join(_HERE, "..", "..", "mr-review", "tools"))
    import review_flow
    r = review_flow.enqueue(ctx.data["project"], ctx.outputs["mr"]["iid"], source="self")
    return {"job_id": r.get("job_id"), "review_task": r.get("task_id"), "same_head": bool(r.get("same_head"))}


def policy(project: str) -> dict:
    """work/policy/<project>.steward.json — per-project steward switches (e.g. {"pair_branch": "prod"})."""
    p = os.path.join(paths.work_dir(), "policy", f"{project}.steward.json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _patch_id(repo: str, rng: str) -> str:
    diff = git(repo, "diff", rng, check=False)
    if not diff.strip():
        return ""
    p = subprocess.run(["git", "-C", repo, "patch-id", "--stable"], input=diff, capture_output=True, text=True,
                       timeout=120)
    return (p.stdout.split() or [""])[0]


def step_pair(ctx) -> dict:
    """§5 ①: the same fix for the release branch (etask: develop + prod). Cut from origin/<pair>, cherry-pick
    the steward's commits, and open a Draft MR ONLY when the patch-id equals the develop change (no conflict
    resolution by a machine). Conflict / different patch -> a note for the human, the develop MR stands."""
    _check_on(ctx)
    d = ctx.data
    pair = str(policy(d["project"]).get("pair_branch") or "")
    if not pair:
        return {"skipped": "no pair_branch in policy"}
    item = _ditem(ctx)
    head = ctx.outputs["push"]["sha"]
    pbranch = d["branch"] + f"-{pair}"
    pwt = d["wt"] + f"-{pair}"
    env, src = _auth(d["wt"])
    git(d["wt"], "fetch", "-q", "--no-recurse-submodules", src, f"+refs/heads/{pair}:refs/remotes/origin/{pair}",
        env=env, timeout=600)
    commits = git(d["wt"], "rev-list", "--reverse", f"{d['base_sha']}..{head}").split()
    if not os.path.isdir(pwt):
        if git(d["wt"], "rev-parse", "--verify", "--quiet", f"refs/heads/{pbranch}", check=False):
            git(d["wt"], "worktree", "add", pwt, pbranch)
        else:
            git(d["wt"], "worktree", "add", "-b", pbranch, pwt, f"origin/{pair}")
    have = set(git(pwt, "log", "--format=%(trailers:key=cherry picked from commit,valueonly)",
                   f"origin/{pair}..HEAD", check=False).split())
    for c in commits:
        if c in have:
            continue
        r = subprocess.run(["git", "-C", pwt, "cherry-pick", "-x", c], capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            subprocess.run(["git", "-C", pwt, "cherry-pick", "--abort"], capture_output=True, timeout=60)
            why = f"cặp {pair}: cherry-pick {c[:10]} xung đột — cần người làm MR {pair}"
            note(item["id"], why)
            N.send(W.work_text(item, "needs_human", why), key=f"work:{item['id']}:pair:{c[:10]}")
            return {"skipped": "conflict", "commit": c}
    want = _patch_id(d["wt"], f"{d['base_sha']}..{head}")
    got = _patch_id(pwt, f"origin/{pair}..HEAD")
    if not want or want != got:
        why = f"cặp {pair}: patch-id khác bản develop ({got[:10]} ≠ {want[:10]}) — không tự mở MR, cần người"
        note(item["id"], why)
        return {"skipped": "patch differs", "want": want, "got": got}
    git(pwt, "push", "-q", src, f"HEAD:refs/heads/{pbranch}", env=env, timeout=600)
    api = gl()
    with api.project_scope(d["gitlab_project_id"]), api.token_scope(gitlab_token()):
        cur = api.open_mrs_from(pbranch)
        if cur:
            mr = cur[0]
        else:
            with L.Ledger() as lg:
                try:
                    lg.consume(item["id"], "mrs_opened", W.BY)
                except L.BudgetExhausted as e:
                    raise E.NeedsHuman(f"hết ngân sách mở MR (cặp {pair}): {e}")
            dev = ctx.outputs["mr"]
            mr = api.create_merge_request(pbranch, f"Draft: {'Feat' if item['kind'] == 'feature' else 'Fix'}: "
                                          f"{item['title']} ({pair})"[:250], pair,
                                          f"Cặp {pair} của !{dev['iid']} ({dev.get('url') or ''}) — cùng patch-id "
                                          f"`{want[:12]}`, cherry-pick -x, không sửa tay.\n\nViệc steward `{item['id']}`.")
            if mr.get("error"):
                raise RuntimeError(f"tạo MR {pair} lỗi {mr.get('status')}: {str(mr.get('message'))[:300]}")
    with L.Ledger(read_only=True) as lg:
        mrs = (lg.get(item["id"])["data"].get("mrs") or [])
    ref = {"iid": mr["iid"], "url": mr.get("web_url"), "branch": pbranch, "sha": git(pwt, "rev-parse", "HEAD"),
           "project_id": d["gitlab_project_id"], "target": pair, "pair_of": ctx.outputs["mr"]["iid"]}
    submit("set", item_id=item["id"], fields={"mrs": [m for m in mrs if m.get("iid") != mr["iid"]] + [ref]})
    N.send(W.work_text(item, "mr", f"cặp {pair}: !{mr['iid']} (patch-id khớp)", mr.get("web_url") or ""),
           key=f"work:{item['id']}:mr:{mr['iid']}")
    return {"iid": mr["iid"], "url": mr.get("web_url"), "patch_id": want}


def shadow_facts(st, d: dict, mr_iid: int, job_id: str) -> dict:
    api = gl()
    with api.project_scope(d["gitlab_project_id"]), api.token_scope(gitlab_token()):
        mr = api.get_merge_request(mr_iid)
        proj = api.project_info()
        disc = api.get_mr_discussions(mr_iid)
    unresolved = sum(1 for x in (disc if isinstance(disc, list) else [])
                     if any(n.get("resolvable") and not n.get("resolved") for n in (x.get("notes") or [])))
    review = {}
    if job_id:
        sys.path.insert(0, os.path.join(_HERE, "..", "..", "mr-review", "tools"))
        import review_common as rc
        import review_post
        job = rc.load_job(job_id)
        review = {"status": job.get("status"), "head_sha": job.get("head_sha")}
        try:
            with open(review_post.review_path(job), encoding="utf-8") as f:
                rv = json.load(f)
            review["blockers"] = sum(1 for x in rv.get("findings") or []
                                     if str(x.get("severity")).lower() in ("blocker", "major"))
        except (OSError, ValueError):
            pass
    files = [f for f in git(d["wt"], "diff", "--name-only", f"{d['base_sha']}..HEAD", check=False).splitlines() if f]
    me = git(d["wt"], "config", "user.email", check=False)
    authors = set(git(d["wt"], "log", "--format=%ae", f"{d['base_sha']}..HEAD", check=False).split())
    return {"target": mr.get("target_branch"), "default_target": d["base"], "draft": bool(mr.get("draft")
            or mr.get("work_in_progress")), "head_sha": (mr.get("diff_refs") or {}).get("head_sha") or mr.get("sha")
            or git(d["wt"], "rev-parse", "HEAD", check=False),          # a fresh MR may not have diff_refs yet
            "verify": _verify_state(st, d), "review": review, "protected": W.protected_hits(d["project"], files),
            "merge_method": proj.get("merge_method") if isinstance(proj, dict) else "",
            "commits_ours": not authors or authors <= {me}, "unresolved": unresolved}


def record_shadow(st, item: dict, d: dict, mr_iid: int, job_id: str) -> dict:
    facts = shadow_facts(st, d, mr_iid, job_id)
    verdict = W.shadow(facts)
    key = f"steward.shadow.{item['id']}.{mr_iid}"
    dg = W.digest([verdict, facts.get("head_sha")])
    if st.get_setting(key) != dg:                 # write down only what changed
        text = ("§6 shadow: LẼ RA MERGE" if verdict["would_merge"] else "§6 shadow: không merge — "
                + "; ".join(verdict["reasons"]))
        note(item["id"], f"!{mr_iid} @ {str(facts.get('head_sha'))[:10]}: {text}")
        st.set_setting(key, dg, by=W.BY)
        if (facts.get("review") or {}).get("status") == "posted":
            N.send(W.work_text(item, "shadow", text), key=f"work:{item['id']}:shadow:{dg}")
    return {**verdict, "facts": facts}


def step_shadow(ctx) -> dict:
    item = _ditem(ctx)
    return record_shadow(ctx.store, item, ctx.data, ctx.outputs["mr"]["iid"], ctx.outputs["review"].get("job_id"))


DELIVER_STEPS = [("push", step_push), ("mr", step_mr), ("pair", step_pair), ("review", step_review),
                 ("shadow", step_shadow)]
REGISTRY = {W.KIND_FIX: FIX_STEPS, W.KIND_DELIVER: DELIVER_STEPS}


# ---------------------------------------------------------------- reconcile (no model turn)
def enqueue(st, item: dict) -> dict:
    return st.add(W.KIND_FIX, item["id"], title=f"steward {item['id']} {item['title']}"[:200],
                  data={"item_id": item["id"], "project": item["project"]}, resource=f"steward:{item['id']}",
                  max_attempts=2)


def reconcile(st=None) -> dict:
    own = st is None
    st = st or store_mod.Store()
    out = {"queued": [], "needs_human": [], "shadow": [], "off": False}
    try:
        from agent_skill_toolkit.workflows.steward import runner as R
        rs = R.local_state()
        if not rs["runner"]:                        # the other machine runs (S4): a started pipeline may finish
            out["not_runner"] = rs["why"]          # through the store's drain hold, nothing new is decided here
            return out
        try:                                       # learning loop: human corrections -> feedback records
            from agent_skill_toolkit.workflows.steward import learn
            out["learned"] = learn.harvest().get("records", 0)
        except Exception as e:  # noqa: BLE001 — never blocks the steward
            out["learned_error"] = f"{type(e).__name__}: {e}"[:200]
        if _off(st):
            out["off"] = True
            return out
        try:
            st.block_orphans()                     # a delivery whose verify failed is blocked, not left queued
        except Exception:  # noqa: BLE001
            pass
        with L.Ledger(read_only=True) as lg:
            planned = [(it, lg.events(it["id"], limit=40)) for it in lg.list(status=("planned",))]
            in_review = lg.list(status=("in_review",))
        for it, ev in planned:
            if W.human_planned(it, ev):
                t = enqueue(st, it)
                if not t.get("duplicate"):
                    out["queued"].append({"item": it["id"], "task": t["id"]})
        since = time.time() - 7 * 86400
        for kind in KINDS:
            for t in st.list(status=("blocked", "failed"), kind=kind, limit=200):
                if float(t.get("updated") or 0) < since:
                    continue
                iid = (t.get("data") or {}).get("item_id")
                with L.Ledger(read_only=True) as lg:
                    it = lg.get(iid) if iid else {}
                if not it or it["status"] not in ("planned", "coding", "in_review"):
                    continue
                why = f"task {t['id']} {t['status']}: {str(t.get('last_error') or '')[:400]}"
                move(iid, "needs_human", why)
                N.send(W.work_text(it, "failed" if t["status"] == "failed" else "needs_human", why),
                       key=f"work:{iid}:task:{t['id']}:{t['status']}")
                out["needs_human"].append(iid)
        for it in in_review:                       # re-judge §6 when the review / head changed
            for m in it["data"].get("mrs") or []:
                d = _deliver_data(st, it["id"], m.get("iid"))
                if not d:
                    continue
                if m.get("pair_of"):                # release-branch pair: only noted, never drives the item
                    try:
                        done = follow_pair(st, it, d, m)
                        if done:
                            out.setdefault("decided", []).append(done)
                    except Exception as e:  # noqa: BLE001
                        out["shadow"].append({"item": it["id"], "mr": m.get("iid"), "error": str(e)[:200]})
                    continue
                try:
                    done = follow_mr(st, it, d, m["iid"])
                    if done:
                        out.setdefault("decided", []).append(done)
                        continue
                    v = record_shadow(st, it, d, m["iid"], _review_job(st, d))
                    out["shadow"].append({"item": it["id"], "mr": m["iid"], "would_merge": v["would_merge"]})
                except Exception as e:  # noqa: BLE001 — GitLab down: try next round
                    out["shadow"].append({"item": it["id"], "mr": m.get("iid"), "error": str(e)[:200]})
        return out
    finally:
        if own:
            st.close()


def follow_pair(st, item: dict, d: dict, m: dict) -> dict:
    """The release-branch pair MR (step_pair) decided by a human: a note + a message; the item's status
    follows the develop MR only (prod is never merged by the steward, so no §6 shadow either)."""
    api = gl()
    with api.project_scope(d["gitlab_project_id"]), api.token_scope(gitlab_token()):
        mr = api.get_merge_request(m["iid"])
    state = (mr or {}).get("state")
    if state not in ("merged", "closed"):
        return {}
    key = f"steward.decided.{item['id']}.{m['iid']}"
    if st.get_setting(key):
        return {}
    by = ((mr.get("merged_by") or mr.get("closed_by") or {}) or {}).get("username") or "người"
    what = "merged" if state == "merged" else "đóng không merge"
    note(item["id"], f"MR cặp {m.get('target') or ''} !{m['iid']} {what} bởi {by} (cặp của !{m.get('pair_of')})")
    N.send(W.work_text(item, "mr", f"MR cặp {m.get('target') or ''} !{m['iid']} {what} bởi {by}",
                       mr.get("web_url") or m.get("url") or ""), key=f"work:{item['id']}:pair:{m['iid']}:{state}")
    st.set_setting(key, state, by=W.BY)
    return {"item": item["id"], "mr": m["iid"], "human": state, "pair": True}


def follow_mr(st, item: dict, d: dict, iid) -> dict:
    """The HUMAN decided the steward's MR on GitLab: merged -> item `merged`; closed unmerged -> `needs_human`.
    Either way the last §6 shadow verdict at that head is written next to the decision (S3 gate metric)."""
    api = gl()
    with api.project_scope(d["gitlab_project_id"]), api.token_scope(gitlab_token()):
        mr = api.get_merge_request(iid)
    state = (mr or {}).get("state")
    if state not in ("merged", "closed"):
        return {}
    key = f"steward.decided.{item['id']}.{iid}"
    if st.get_setting(key):
        return {}
    try:
        verdict = record_shadow(st, item, d, iid, _review_job(st, d))      # the verdict at the decided head
    except Exception:  # noqa: BLE001
        verdict = {"would_merge": None, "reasons": ["không chấm được lúc người quyết"]}
    from agent_skill_toolkit.workflows.steward import metrics as M
    by = ((mr.get("merged_by") or mr.get("closed_by") or {}) or {}).get("username") or ""
    M.record_shadow_outcome({"item": item["id"], "mr": iid, "human": state, "by": by,
                             "would_merge": verdict.get("would_merge"), "reasons": verdict.get("reasons", []),
                             "head": (mr.get("diff_refs") or {}).get("head_sha") or mr.get("sha")})
    if state == "merged":
        move(item["id"], "merged", f"MR !{iid} merged bởi {by or 'người'}")
    else:
        move(item["id"], "needs_human", f"MR !{iid} bị đóng không merge (bởi {by or 'người'})")
    agree = verdict.get("would_merge") == (state == "merged")
    note(item["id"], f"Người {('merge' if state == 'merged' else 'đóng')} !{iid}; §6 shadow lúc đó: "
                     f"{'lẽ ra merge' if verdict.get('would_merge') else 'không merge'} → "
                     f"{'KHỚP' if agree else 'LỆCH'} — " + "; ".join(verdict.get("reasons") or [])[:600])
    st.set_setting(key, state, by=W.BY)
    return {"item": item["id"], "mr": iid, "human": state, "agree": agree}


def _deliver_data(st, item_id: str, iid) -> dict:
    for t in st.list(kind=W.KIND_DELIVER, limit=200):
        if (t.get("data") or {}).get("item_id") == item_id and t["status"] == "done":
            return t["data"]
    return {}


def _review_job(st, d: dict) -> str:
    for t in st.list(kind=W.KIND_DELIVER, limit=200):
        if (t.get("data") or {}).get("item_id") == d.get("item_id"):
            cp = next((c for c in st.checkpoints(t["id"], valid_only=True) if c["step"] == "review"), None)
            if cp:
                return (cp.get("data") or {}).get("job_id") or ""
    return ""


# ---------------------------------------------------------------- CLI
def work(once: bool, interval: int, owner: str) -> dict:
    verify = None
    try:
        verify = _verify_mod()
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] verify unavailable: {e}", file=sys.stderr)
    reg = dict(REGISTRY, **(verify.REGISTRY if verify else {}))
    ran = []
    with store_mod.Store() as st:
        while True:
            rec = reconcile(st)
            if rec["queued"] or rec["needs_human"]:
                print(json.dumps({"reconcile": rec}, ensure_ascii=False), file=sys.stderr, flush=True)
            res = {"status": "idle"} if rec["off"] else E.work_once(st, owner, reg, lease_s=900)
            if res.get("status") != "idle":
                ran.append(res)
                print(json.dumps(res, ensure_ascii=False, default=str)[:2000], file=sys.stderr, flush=True)
                continue
            if once:
                return {"ran": ran, "reconcile": rec}
            time.sleep(interval)


def start(item_id: str, reason: str) -> dict:
    human.require("steward start (= [Làm])")
    with L.Ledger(read_only=True) as lg:
        it = lg.get(item_id)
    if not it:
        raise SystemExit(f"không có việc {item_id}")
    if it["status"] != "planned":
        r = L.submit(L.new_op("status", L.human_label(), item_id=item_id, to="planned",
                              reason=reason or "người dùng: steward start"))
        if not r.get("applied", True):
            raise SystemExit("máy này không phải máy ghi sổ — chạy trên máy ghi")
    with store_mod.Store() as st:
        rec = reconcile(st)
    return {"item": item_id, **rec}


def status(as_json: bool):
    with store_mod.Store() as st:
        rows = []
        for k in KINDS:
            rows += st.list(kind=k, limit=50)
        off = _off(st)
    rows.sort(key=lambda t: -float(t.get("updated") or 0))
    if as_json:
        print(json.dumps({"off": off, "tasks": rows}, ensure_ascii=False, default=str, indent=2))
        return
    print(f"steward: {'TẮT' if off else 'bật'}")
    for t in rows[:30]:
        print(f"  {t['id']} {t['kind']:<16} {t['status']:<12} {t.get('step') or '-':<9} {t['title'][:70]}"
              + (f"\n      {str(t.get('last_error') or '')[:160]}" if t["status"] in ("blocked", "failed") else ""))


def install_timer(dry: bool):
    root = paths.toolkit_root()
    log = os.path.join(paths.state_path("logs"), "steward.log")
    if platform.system() != "Linux":
        print(json.dumps({"error": True, "message": "ngoài Linux: chạy `agentkit.py steward work` trong một tab"},
                         ensure_ascii=False))
        return
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    files = {
        os.path.join(unit_dir, f"{UNIT}.service"): f"""[Unit]
Description=Agent-Skill-Toolkit: steward S2 — việc [Làm] -> agent -> Draft MR -> review -> §6 shadow

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PYTHONUTF8=1
ExecStart={sys.executable or 'python3'} agentkit.py steward work --once
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=6h
Nice=5
""",
        os.path.join(unit_dir, f"{UNIT}.timer"): """[Unit]
Description=5 phút/lần: steward nhận việc [Làm] (đang chạy thì lượt sau chờ)

[Timer]
OnCalendar=*:0/5
Persistent=true

[Install]
WantedBy=timers.target
"""}
    if dry:
        print(json.dumps({"would_write": files}, ensure_ascii=False, indent=2))
        return
    os.makedirs(unit_dir, exist_ok=True)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    for p, text in files.items():
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    print(json.dumps({"installed": list(files), "log": log}, ensure_ascii=False))


def uninstall_timer():
    if platform.system() == "Linux":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for ext in ("timer", "service"):
            p = os.path.expanduser(f"~/.config/systemd/user/{UNIT}.{ext}")
            if os.path.isfile(p):
                os.remove(p)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(json.dumps({"uninstalled": UNIT}))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("work")
    w.add_argument("--once", action="store_true")
    w.add_argument("--interval", type=int, default=60)
    w.add_argument("--owner", default=f"steward@{socket.gethostname()}:{os.getpid()}")
    sub.add_parser("reconcile")
    s = sub.add_parser("start")
    s.add_argument("item")
    s.add_argument("--reason", default="")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    sub.add_parser("off")
    sub.add_parser("on")
    t = sub.add_parser("install-timer")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")
    a = p.parse_args(argv)
    if a.cmd == "work":
        print(json.dumps(work(a.once, a.interval, a.owner), ensure_ascii=False, default=str)[:4000])
    elif a.cmd == "reconcile":
        print(json.dumps(reconcile(), ensure_ascii=False, indent=2))
    elif a.cmd == "start":
        print(json.dumps(start(a.item, a.reason), ensure_ascii=False, indent=2))
    elif a.cmd == "status":
        status(a.json)
    elif a.cmd in ("off", "on"):
        with store_mod.Store() as st:
            if a.cmd == "off":
                st.set_setting(W.OFF_KEY, time.strftime("%Y-%m-%dT%H:%M:%S"), by="cli")
            else:
                with st._tx():
                    st.db.execute("delete from settings where key=?", (W.OFF_KEY,))
        print(json.dumps({"steward": a.cmd}))
    elif a.cmd == "install-timer":
        install_timer(a.dry_run)
    else:
        uninstall_timer()
    return 0


if __name__ == "__main__":
    sys.exit(main())
