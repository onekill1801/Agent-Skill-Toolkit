"""CHANGELOG theo chuẩn Keep a Changelog 1.1.0 cho MỌI repo trong registry (work/projects.json).

Một "phiên bản" = một tag build trên nhánh release (vd `prod-econ.0.279.45`); repo không có tag build
thì phiên bản = ngày có thay đổi vào nhánh release. `[Unreleased]` = đã vào nhánh release, chưa có tag.

Cấu hình (tuỳ chọn) trong projects.json, khoá `changelog` của project — thiếu khoá nào thì tự nhận:
    "changelog": {
      "release_branch": "prod",            # mặc định: environments.prod|sandbox.deployed_branch có trên origin, rồi prod/main/master
      "tag_prefix": "prod-econ.",          # mặc định: họ tag prod* mới nhất nằm trên nhánh release; "" = theo ngày
      "targets": ["develop", "prod"],      # nhánh đích MR được tính khi gộp (mặc định: nhánh env + develop/uat/main/master)
      "file": "work:changelogs/<project>/CHANGELOG.md",   # hoặc "repo:CHANGELOG.md" (trong clone)
      "auto": true,                        # bật tự kích hoạt (mặc định TẮT — watch chỉ chạy project có auto=true)
      "last": 15,                          # số phiên bản gần nhất xét
      "publish": {"mode": "mr"}            # tuỳ chọn: có tag build mới -> commit CHANGELOG.md vào nhánh
                                           # chore/changelog-<ver> + mở MR vào nhánh release (KHÔNG merge)
    }

Sinh file: chỉ đọc git local (log/tag/fetch). `publish`: ghi qua GitLab API (tạo nhánh + commit + MR),
không đụng clone local; chỉ khi có phiên bản mới CÓ thay đổi (MR changelog merge xong không tự lặp).
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
import urllib.parse

from agent_skill_toolkit.core import env, paths

CATEGORIES = ["Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"]
DEFAULT_TARGETS = {"develop", "dev", "uat", "prod", "main", "master"}
SKIP_TYPES = {"test", "tests", "chore", "ci", "docs", "doc", "style", "build", "sync", "merge", "wip"}
SKIP_TITLE = re.compile(r"whitelist|GuardTest|ArchTest|^Sync\b|^Merge\b|^Revert \"Merge", re.I)
SECURITY_HINT = re.compile(r"\b(security|pentest|xss|csrf|idor|bola|sanitiz\w*|bảo mật|lỗ hổng)\b", re.I)
LEGACY_PREFIX = re.compile(
    r"^(CREATE|ADD|FIX|UPDATE|CHANGE|BACKFILL|REMOVE|DELETE|DEPRECATE|PERF|REFACTOR|HOTFIX)_\s*", re.I)
CONV = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*(?P<desc>.+)$")
LEGACY_MAP = {"create": "Added", "add": "Added", "fix": "Fixed", "hotfix": "Fixed", "backfill": "Fixed",
              "update": "Changed", "change": "Changed", "perf": "Changed", "refactor": "Changed",
              "remove": "Removed", "delete": "Removed", "deprecate": "Deprecated"}
CONV_MAP = {"feat": "Added", "feature": "Added", "add": "Added", "fix": "Fixed", "hotfix": "Fixed",
            "bugfix": "Fixed", "perf": "Changed", "refactor": "Changed", "change": "Changed",
            "update": "Changed", "remove": "Removed", "deprecate": "Deprecated",
            "security": "Security", "sec": "Security", "revert": "Changed"}
FIRST_WORD = {"added": "Added", "add": "Added", "fixed": "Fixed", "solve": "Fixed", "fix": "Fixed",
              "remove": "Removed", "removed": "Removed"}
ENV_SUFFIX = re.compile(r"\s*[\(\[]\s*(prod|develop|dev|vitess|uat|rfc|sandbox)\s*[\)\]]\s*$", re.I)
MERGE_SUBJ = re.compile(r"Merge branch '([^']+)'(?: into '([^']+)')?")
MR_REF = re.compile(r"See merge request [\w./-]+!(\d+)")
VERSION_TAG = r"\d+(?:\.\d+)+$"


class ChangelogError(Exception):
    pass


# ------------------------------------------------------------------ git

def _git(repo, *args, timeout=120, check=True):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    if check and r.returncode != 0:
        raise ChangelogError(f"git {' '.join(args[:3])}: {r.stderr.strip()[:300]}")
    return r.stdout


def _ref_exists(repo, ref):
    return bool(_git(repo, "rev-parse", "-q", "--verify", ref + "^{commit}", check=False).strip())


def web_url(repo):
    """https://host/group/repo từ remote origin (bỏ thông tin đăng nhập)."""
    url = _git(repo, "remote", "get-url", "origin", check=False).strip()
    m = re.match(r"^(?:https?://)?(?:[^@/]+@)?([^/:]+)[:/](.+?)(?:\.git)?/?$", url)
    return f"https://{m.group(1)}/{m.group(2)}" if m else ""


def _auth_env(repo):
    """Biến môi trường để git fetch bằng token GitLab của toolkit (.env GITLAB_PRIVATE_TOKEN) thay cho
    thông tin đăng nhập cũ trong URL remote — qua GIT_CONFIG_* nên token không nằm trên dòng lệnh."""
    token = env.get("GITLAB_PRIVATE_TOKEN")
    gl = (env.get("GITLAB_URL") or "").rstrip("/")
    url = web_url(repo)
    if not token or not url or (gl and not url.startswith(gl.split("/api")[0])):
        return None, None
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    extra = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
             "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}", "GIT_TERMINAL_PROMPT": "0"}
    return dict(os.environ, **extra), url + ".git"


def fetch(repo, branch, timeout=90):
    """Lấy nhánh release + tag về ref remote (không đụng nhánh đang làm). -> (ok, message)."""
    renv, url = _auth_env(repo)
    source = url or "origin"  # URL sạch + header token; không có token thì dùng remote như cũ
    cmd = ["git", "-C", repo, "fetch", "-q", "--no-recurse-submodules", source,
           f"+refs/heads/{branch}:refs/remotes/origin/{branch}", "+refs/tags/*:refs/tags/*"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=renv or dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return r.returncode == 0, r.stderr.strip()[:200]
    except subprocess.TimeoutExpired:
        return False, "fetch timeout"


# ------------------------------------------------------------------ registry + cấu hình

def registry():
    path = os.path.join(paths.work_dir(), "projects.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def clone_path(entry):
    cd = (entry or {}).get("clone_dir") or ""
    if not cd:
        return ""
    if cd.startswith("work:"):
        return os.path.join(paths.work_dir(), *cd[5:].split("/"))
    return cd if os.path.isabs(cd) else os.path.join(paths.toolkit_root(), cd)


def _env_branches(entry):
    envs = entry.get("environments") or {}
    out = {}
    for name, env in envs.items():
        if isinstance(env, dict):
            b = env.get("deployed_branch") or env.get("branch") or (env.get("jenkins") or {}).get("branch")
            if b:
                out[name] = b
    return out


def detect_release_branch(repo, entry):
    envb = _env_branches(entry)
    for cand in [envb.get("prod"), envb.get("sandbox"), "prod", "id_prod", "main", "master"]:
        if cand and _ref_exists(repo, f"origin/{cand}"):
            return cand
    return None


def version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _family(tag):
    m = re.match(r"^(.*?)" + VERSION_TAG, tag)
    return m.group(1) if m else None


def detect_tag_prefix(repo, branch):
    """Họ tag build prod* có tag mới nhất nằm trên nhánh release; không có -> '' (theo ngày)."""
    rows = _git(repo, "for-each-ref", "--sort=-creatordate", "--count=400",
                "--format=%(refname:short)", "refs/tags").split()
    seen = set()
    for tag in rows:
        fam = _family(tag)
        if fam is None or fam in seen or not fam.lower().startswith("prod"):
            continue
        seen.add(fam)
        r = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", tag, f"origin/{branch}"],
                           capture_output=True)
        if r.returncode == 0:
            return fam
    return ""


def resolve(project, entry=None, overrides=None):
    """Cấu hình đầy đủ của một project (khoá thiếu được tự nhận)."""
    entry = entry if entry is not None else registry().get(project)
    if entry is None:
        raise ChangelogError(f"project '{project}' không có trong work/projects.json")
    repo = clone_path(entry)
    if not repo or not os.path.isdir(os.path.join(repo, ".git")) and not os.path.isfile(os.path.join(repo, ".git")):
        raise ChangelogError(f"'{project}': chưa có clone ({entry.get('clone_dir')})")
    cfg = dict(entry.get("changelog") or {})
    cfg.update({k: v for k, v in (overrides or {}).items() if v is not None})
    detected = []
    if not cfg.get("release_branch"):
        cfg["release_branch"] = detect_release_branch(repo, entry)
        detected.append("release_branch")
    if not cfg["release_branch"]:
        raise ChangelogError(f"'{project}': không tìm được nhánh release trên origin")
    if "tag_prefix" not in cfg:
        cfg["tag_prefix"] = detect_tag_prefix(repo, cfg["release_branch"])
        detected.append("tag_prefix")
    targets = set(cfg.get("targets") or []) or (DEFAULT_TARGETS | set(_env_branches(entry).values()))
    targets.add(cfg["release_branch"])
    cfg["targets"] = sorted(targets)
    cfg.setdefault("file", f"work:changelogs/{project}/CHANGELOG.md")
    cfg.setdefault("auto", False)
    cfg.setdefault("last", 15)
    pub = cfg.get("publish")
    if pub:
        pub = dict(pub) if isinstance(pub, dict) else {"mode": "mr"}
        pub.setdefault("mode", "mr")
        pub.setdefault("target", cfg["release_branch"])
        pub.setdefault("path", "CHANGELOG.md")
        pub.setdefault("branch_prefix", "chore/changelog-")
    cfg.update(project=project, repo=repo, web=web_url(repo), detected=detected, publish=pub or None,
               gitlab_project_id=entry.get("gitlab_project_id"), path=output_path(cfg["file"], repo))
    return cfg


def output_path(spec, repo):
    if spec.startswith("repo:"):
        return os.path.join(repo, *spec[5:].split("/"))
    if spec.startswith("work:"):
        return os.path.join(paths.work_dir(), *spec[5:].split("/"))
    return spec if os.path.isabs(spec) else os.path.join(paths.toolkit_root(), spec)


# ------------------------------------------------------------------ phân loại

def classify(title):
    """-> (category | None nếu bỏ qua, mô tả sạch, breaking?)"""
    t = title.strip()
    legacy = LEGACY_PREFIX.match(t)
    category = None
    if legacy:
        category = LEGACY_MAP.get(legacy.group(1).lower())
        t = re.sub(r"^\([^)]*\)!?:\s*", "", t[legacy.end():])  # FIX_(scope): ...
    breaking = False
    conv = CONV.match(t)
    if conv:
        ctype = conv.group("type").lower()
        if ctype in SKIP_TYPES:
            return None, t, False
        if ctype in CONV_MAP:  # kiểu conventional bên trong thắng tiền tố cũ (UPDATE_feat(...))
            category = CONV_MAP[ctype]
            if (conv.group("scope") or "").lower() == "security":
                category = "Security"
            breaking = bool(conv.group("bang"))
            t = conv.group("desc")
    elif not legacy:
        category = FIRST_WORD.get(t.split(" ", 1)[0].lower(), "Changed")
    if SKIP_TITLE.search(title):
        return None, t, False
    if category not in ("Removed", "Deprecated") and SECURITY_HINT.search(title):
        category = "Security"
    desc = ENV_SUFFIX.sub("", t).strip().rstrip(".")
    return category or "Changed", desc[:1].upper() + desc[1:], breaking


def _norm(text):
    text = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _branch_key(branch, targets):
    if not branch or branch in targets:
        return None
    base = branch.split("/", 1)[-1]
    base = re.sub(r"[-_](prod|vitess|develop|dev|uat|rfc|sandbox)(-\d+)?$", "", base, flags=re.I)
    return "b:" + base.lower()


# ------------------------------------------------------------------ đọc thay đổi

def _commits(repo, *rev_args):
    raw = _git(repo, "log", "--date=short", "--format=%x1e%h%x1f%p%x1f%ad%x1f%an%x1f%s%x1f%b", *rev_args)
    out = []
    for rec in raw.split("\x1e"):
        if not rec.strip():
            continue
        sha, parents, date, author, subject, body = rec.split("\x1f", 5)
        mr = MR_REF.search(body)
        lines = [l.strip() for l in body.splitlines()
                 if l.strip() and not l.startswith("See merge request") and not l.startswith("#")]
        m = MERGE_SUBJ.search(subject)
        out.append({"sha": sha, "parents": parents.split(), "date": date, "author": author,
                    "mr": mr.group(1) if mr else None,
                    "title": lines[0] if (mr and lines) else subject,
                    "src": m.group(1) if m else None, "dst": m.group(2) if m else None})
    return out


def changes(cfg, rev_range):
    """Thay đổi vào nhánh release (first-parent) trong rev_range; MR gộp -> các MR bên trong."""
    targets = set(cfg["targets"])
    items = []
    for c in _commits(cfg["repo"], "--first-parent", rev_range):
        if len(c["parents"]) > 1:
            inner = [m for m in _commits(cfg["repo"], "--merges", f"{c['parents'][0]}..{c['parents'][1]}")
                     if m["mr"] and (m["dst"] or "develop") in targets]
            if inner:
                items += inner
                continue
        items.append(c)
    return items


def build_entries(items, seen, targets):
    """Gom theo nhóm; cặp MR cùng thay đổi (develop + *-prod...) chỉ một dòng, ở phiên bản đầu tiên."""
    groups = {c: [] for c in CATEGORIES}
    by_key = {}
    for it in reversed(items):  # cũ -> mới
        category, desc, breaking = classify(it["title"])
        if category is None:
            continue
        keys = {k for k in ("t:" + _norm(desc), _branch_key(it["src"], targets)) if k}
        if keys & seen:
            entry = next((by_key[k] for k in keys if k in by_key), None)
            if entry and it["mr"] and it["mr"] not in entry["mrs"]:
                entry["mrs"].append(it["mr"])
            continue
        entry = {"desc": desc, "breaking": breaking, "mrs": [it["mr"]] if it["mr"] else [],
                 "sha": None if it["mr"] else it["sha"], "author": it["author"]}
        groups[category].append(entry)
        seen |= keys
        for k in keys:
            by_key[k] = entry
    return groups


def render_section(heading, groups, web, authors=False):
    lines = [f"## {heading}", ""]
    empty = True
    for cat in CATEGORIES:
        if not groups[cat]:
            continue
        empty = False
        lines += [f"### {cat}", ""]
        for e in groups[cat]:
            refs = ", ".join(f"[!{m}]({web}/-/merge_requests/{m})" if web else f"!{m}" for m in e["mrs"]) \
                or f"`{e['sha']}`"
            who = f" — @{e['author']}" if authors else ""
            lines.append(f"- {'**BREAKING** ' if e['breaking'] else ''}{e['desc']} ({refs}){who}")
        lines.append("")
    if empty:
        lines += ["_Không có thay đổi ảnh hưởng người dùng (build lại / chỉ test, cấu hình)._", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ phiên bản

def versions(cfg):
    """[(version, ref, prev_ref, date)] cũ -> mới, tối đa cfg['last'] bản."""
    repo, branch, prefix = cfg["repo"], f"origin/{cfg['release_branch']}", cfg["tag_prefix"]
    out = []
    if prefix:
        tags = [t for t in _git(repo, "tag", "-l", prefix + "*", "--merged", branch).split()
                if re.fullmatch(re.escape(prefix) + VERSION_TAG, t)]
        tags.sort(key=lambda t: version_key(t[len(prefix):]))
        window = tags[-(int(cfg["last"]) + 1):]
        for prev, cur in zip(window, window[1:]):
            date = _git(repo, "log", "-1", "--format=%ad", "--date=short", cur).strip()
            out.append((cur[len(prefix):], cur, prev, date))
        return out, (window[-1] if window else None)
    # không có tag build: mỗi ngày có commit vào nhánh release = một phiên bản
    rows = _git(repo, "log", "--first-parent", "--format=%H %ad", "--date=short", "-n", "400", branch).split("\n")
    by_day = {}
    for row in rows:
        if row.strip():
            sha, day = row.split()
            by_day.setdefault(day, []).append(sha)  # mới -> cũ
    days = sorted(by_day)[-int(cfg["last"]):]
    for day in days:
        newest, oldest = by_day[day][0], by_day[day][-1]
        parent = _git(repo, "rev-parse", "-q", "--verify", oldest + "^1", check=False).strip()
        out.append((day, newest, parent or None, day))
    return out, None  # theo ngày thì không có [Unreleased]


HEADER = """# Changelog

Mọi thay đổi đáng chú ý của {project} được ghi tại đây.

Định dạng theo [Keep a Changelog](https://keepachangelog.com/vi/1.1.0/).
{scheme}
Sinh bởi Agent-Skill-Toolkit: `python agentkit.py changelog generate --project {project} --write`.
Mục phiên bản có thể sửa tay — lần sinh sau không ghi đè mục đã có.
"""


def _parse_existing(text):
    sections = {}
    for part in re.split(r"(?m)^(?=## \[)", text)[1:]:
        m = re.match(r"## \[([^\]]+)\]", part)
        if m and m.group(1) != "Unreleased":
            sections[m.group(1)] = re.split(r"(?m)^\[[^\]]+\]: ", part)[0].rstrip() + "\n"
    return sections


def generate(cfg, authors=False, existing_text=None):
    """-> (nội dung file, danh sách phiên bản mới thêm). existing_text: bản có sẵn (vd file trên nhánh
    release) thay cho file local."""
    path, web, prefix = cfg["path"], cfg["web"], cfg["tag_prefix"]
    existing = {}
    if existing_text is not None:
        existing = _parse_existing(existing_text)
    elif os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            existing = _parse_existing(f.read())
    vers, last_tag = versions(cfg)
    if not vers and not last_tag:
        raise ChangelogError(f"'{cfg['project']}': chưa có phiên bản nào trên origin/{cfg['release_branch']}")
    seen, sections, links = set(), {}, {}
    targets = set(cfg["targets"])
    for ver, ref, prev, date in vers:
        rng = f"{prev}..{ref}" if prev else ref
        heading = f"[{ver}] - {date}" if prefix else f"[{ver}]"
        groups = build_entries(changes(cfg, rng), seen, targets)
        sections[ver] = existing.get(ver) or render_section(heading, groups, web, authors)
        if web:
            links[ver] = f"{web}/-/compare/{prev}...{ref}" if prev else f"{web}/-/commit/{ref}"
    unreleased = ""
    if prefix and last_tag:
        groups = build_entries(changes(cfg, f"{last_tag}..origin/{cfg['release_branch']}"), seen, targets)
        unreleased = render_section("[Unreleased]", groups, web, authors) + "\n"
    for v, text in existing.items():
        sections.setdefault(v, text)
    order = sorted(sections, key=version_key, reverse=True)
    link_lines = []
    if web and unreleased:
        link_lines.append(f"[Unreleased]: {web}/-/compare/{last_tag}...{cfg['release_branch']}")
    link_lines += [f"[{v}]: {links[v]}" for v in order if v in links]
    scheme = (f"Phiên bản = tag build `{prefix}<version>` trên nhánh `{cfg['release_branch']}`; "
              f"`[Unreleased]` = đã vào `{cfg['release_branch']}` nhưng chưa có bản build."
              if prefix else
              f"Repo chưa có tag build: mỗi mục = một ngày có thay đổi vào nhánh `{cfg['release_branch']}`.")
    doc = (HEADER.format(project=cfg["project"], scheme=scheme) + "\n" + unreleased
           + "\n".join(sections[v] for v in order) + "\n" + "\n".join(link_lines) + "\n")
    doc = re.sub(r"\n{3,}", "\n\n", doc)
    return doc, [v for v in order if v not in existing]


def write(cfg, doc):
    os.makedirs(os.path.dirname(cfg["path"]), exist_ok=True)
    tmp = cfg["path"] + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(doc)
    os.replace(tmp, cfg["path"])


# ------------------------------------------------------------------ publish (MR vào nhánh release)

EMPTY_MARK = "_Không có thay đổi"


def _section_has_changes(doc, ver):
    m = re.search(r"(?ms)^## \[" + re.escape(ver) + r"\].*?(?=^## \[|^\[[^\]]+\]: |\Z)", doc)
    return bool(m) and EMPTY_MARK not in m.group(0) and re.search(r"(?m)^- ", m.group(0)) is not None


def publish(cfg, dry_run=False, authors=False):
    """Có tag build mới -> commit CHANGELOG.md (qua GitLab API) vào nhánh `chore/changelog-<ver>` tách từ
    nhánh release, mở MR vào nhánh release. Đã có MR changelog đang mở -> commit thêm vào nhánh đó + đổi
    tiêu đề. KHÔNG merge. Nội dung gốc = file trên nhánh MR đang mở / nhánh release (mục đã có giữ nguyên).
    -> {"status": "noop"|"would-publish"|"published"|"updated", ...}"""
    from agent_skill_toolkit.integrations import gitlab

    pub = cfg.get("publish")
    if not pub:
        raise ChangelogError(f"'{cfg['project']}': chưa bật changelog.publish trong projects.json")
    if not cfg.get("gitlab_project_id"):
        raise ChangelogError(f"'{cfg['project']}': registry thiếu gitlab_project_id")
    gl = gitlab.Client(cfg["gitlab_project_id"])
    target, fpath = pub["target"], pub["path"]

    def call(path, method="GET", data=None):
        r = gitlab.request(gl._api(path), method=method, data=data)
        if isinstance(r, dict) and r.get("error") and r.get("status") != 404:
            hint = " (có thể đã ghi — kiểm tra trên GitLab trước khi chạy lại)" if r.get("uncertain") else ""
            raise ChangelogError(f"GitLab {method} {path.split('?')[0]}: {r.get('status')} "
                                 f"{str(r.get('message'))[:200]}{hint}")
        return r

    q = urllib.parse.urlencode({"state": "opened", "target_branch": target, "per_page": 50})
    open_mr = next((m for m in call(f"/merge_requests?{q}") or []
                    if str(m.get("source_branch", "")).startswith(pub["branch_prefix"])), None)
    base = open_mr["source_branch"] if open_mr else target
    fq = urllib.parse.quote(fpath, safe="")
    cur = call(f"/repository/files/{fq}?ref={urllib.parse.quote(base, safe='')}")
    remote = None
    if isinstance(cur, dict) and not cur.get("error"):
        remote = base64.b64decode(cur.get("content") or "").decode("utf-8")
    doc, added = generate(cfg, authors=authors, existing_text=remote or "")
    real = [v for v in added if _section_has_changes(doc, v)]
    out = {"target": target, "base": base, "file": fpath, "added": added, "with_changes": real,
           "open_mr": open_mr and open_mr.get("web_url")}
    if not real:  # chỉ Unreleased đổi, hoặc bản build chỉ có commit changelog -> không mở MR (tránh lặp)
        return dict(out, status="noop")
    newest = max(real, key=version_key)
    tag = f"{cfg['tag_prefix']}{newest}" if cfg["tag_prefix"] else newest
    title = f"docs(changelog): {tag}"
    branch = open_mr["source_branch"] if open_mr else f"{pub['branch_prefix']}{newest}"
    vers = ", ".join(sorted(real, key=version_key, reverse=True))
    message = f"docs(changelog): cập nhật CHANGELOG tới {tag}\n\nPhiên bản mới: {vers}"
    out.update(branch=branch, title=title)
    if dry_run:
        return dict(out, status="would-publish", preview=doc)
    body = {"branch": branch, "commit_message": message,
            "actions": [{"action": "update" if remote is not None else "create", "file_path": fpath,
                         "content": doc}]}
    if not open_mr:
        body["start_branch"] = target
    commit = call("/repository/commits", "POST", body)
    out["commit"] = commit.get("short_id")
    desc = (f"Cập nhật `{fpath}` theo [Keep a Changelog](https://keepachangelog.com/vi/1.1.0/) cho bản build "
            f"mới trên `{target}`.\n\nPhiên bản thêm: {vers}\n\nChỉ đổi tài liệu, không đổi code. "
            f"Có thể sửa tay nội dung trong MR — lần sinh sau giữ nguyên mục đã có.")
    if open_mr:
        call(f"/merge_requests/{open_mr['iid']}", "PUT", {"title": title, "description": desc})
        return dict(out, status="updated", mr=open_mr.get("web_url"))
    mr = call("/merge_requests", "POST", {"source_branch": branch, "target_branch": target, "title": title,
                                          "description": desc, "remove_source_branch": True})
    return dict(out, status="published", mr=mr.get("web_url"))


# ------------------------------------------------------------------ tự kích hoạt

STATE_FILE = ("changelog", "state.json")


def _load_state():
    try:
        with open(paths.state_path(*STATE_FILE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state):
    path = paths.state_dir(*STATE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def fingerprint(cfg):
    """Dấu nhận biết thay đổi: đầu nhánh release + tag build mới nhất + cấu hình."""
    repo = cfg["repo"]
    head = _git(repo, "rev-parse", f"origin/{cfg['release_branch']}", check=False).strip()
    tag = ""
    if cfg["tag_prefix"]:
        tags = _git(repo, "tag", "-l", cfg["tag_prefix"] + "*", "--merged", f"origin/{cfg['release_branch']}").split()
        tags = [t for t in tags if re.fullmatch(re.escape(cfg["tag_prefix"]) + VERSION_TAG, t)]
        tag = max(tags, key=lambda t: version_key(t[len(cfg["tag_prefix"]):])) if tags else ""
    conf = json.dumps({k: cfg[k] for k in ("release_branch", "tag_prefix", "targets", "file")}, sort_keys=True)
    return {"head": head, "tag": tag, "conf": hashlib.sha1(conf.encode()).hexdigest()[:12]}


def last_activity_days(cfg):
    ts = _git(cfg["repo"], "log", "-1", "--format=%ct", f"origin/{cfg['release_branch']}", check=False).strip()
    return (time.time() - int(ts)) / 86400 if ts.isdigit() else None


def watch(projects=None, do_fetch=True, active_days=60, force=False, dry_run=False, log=print):
    """Một lượt: mỗi project đủ điều kiện -> fetch -> nếu nhánh release/tag build đổi thì sinh lại.

    Điều kiện tự kích hoạt (tất cả phải đúng):
      1. project bật `changelog.auto: true` trong projects.json (mặc định TẮT); hoặc được chỉ định bằng `projects`
      2. có clone trên máy và tìm được nhánh release trên origin
      3. đầu nhánh release hoặc tag build mới nhất khác lần chạy trước (hoặc file chưa có / cấu hình đổi)
    """
    reg = registry()
    names = projects or sorted(reg)
    state = _load_state()
    report = []
    for name in names:
        entry = reg.get(name)
        row = {"project": name}
        try:
            if entry is None:
                raise ChangelogError("không có trong registry")
            explicit = (entry.get("changelog") or {}).get("auto") is True
            if not explicit and not projects:
                row["status"] = "skip:auto tắt"
                report.append(row)
                continue
            try:
                cfg = resolve(name, entry)
            except ChangelogError as e:
                if explicit or projects:
                    raise
                row["status"] = f"skip:{str(e).split(': ', 1)[-1]}"
                report.append(row)
                continue
            if do_fetch:
                ok, msg = fetch(cfg["repo"], cfg["release_branch"])
                if not ok:
                    row["fetch"] = f"lỗi ({msg}) — dùng ref local"
                if "tag_prefix" in cfg["detected"]:  # tag mới vừa về -> nhận lại họ tag
                    cfg = resolve(name, entry)
            age = last_activity_days(cfg)
            if not explicit and not projects and (age is None or age > active_days):
                row["status"] = f"skip:không hoạt động ({'?' if age is None else int(age)} ngày)"
                report.append(row)
                continue
            fp = fingerprint(cfg)
            prev = state.get(name, {})
            missing = not os.path.isfile(cfg["path"])
            if not force and not missing and {k: prev.get(k) for k in fp} == fp:
                row["status"] = "unchanged"
                report.append(row)
                continue
            doc, added = generate(cfg)
            row.update(release_branch=cfg["release_branch"], tag_prefix=cfg["tag_prefix"], file=cfg["path"],
                       added=added)
            if dry_run:
                row["status"] = "would-update"
            else:
                write(cfg, doc)
                row["status"] = "updated"
                if cfg.get("publish"):
                    res = publish(cfg)  # lỗi -> không lưu state -> lượt sau thử lại
                    row["publish"] = {k: res.get(k) for k in ("status", "mr", "branch", "with_changes")}
                state[name] = dict(fp, updated=time.strftime("%Y-%m-%d %H:%M:%S"), file=cfg["path"])
        except (ChangelogError, subprocess.TimeoutExpired, OSError) as e:
            row["status"] = f"error: {e}"
        report.append(row)
        if row.get("status") in ("updated", "would-update") or str(row.get("status", "")).startswith("error"):
            log(json.dumps(row, ensure_ascii=False))
    if not dry_run:
        _save_state(state)
    return report
