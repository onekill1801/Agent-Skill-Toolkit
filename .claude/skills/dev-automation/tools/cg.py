#!/usr/bin/env python3
"""Codegraph for worktrees — cheap per-worktree index + diff impact, for any agent.

Indexing a big repo from scratch takes minutes; codegraph's `sync` is content-based, so
COPYING an existing index into a fresh worktree and syncing only touches the files
that differ (measured on etask: same commit 0.6 s; 395 files apart ≈ 70 s).

Seed (the index we copy), first match wins:
  1. work/cache/codegraph-seeds/<project_id>/      (refreshed after every prepare)
  2. <clone_dir>/.codegraph                          (registry clone already indexed)
  3. projects.json "codegraph_seed": "<dir with .codegraph>"
  none → full `codegraph init` (bounded by CODEGRAPH_INIT_TIMEOUT, default 600 s)

Diff analysis (for reviews / verify): map the diff's new-side hunks to the methods they
touch (read-only SQLite read of the index), list their callers OUTSIDE the diff, the
affected tests (`codegraph affected`), and a small task context. Written to
<worktree>.codegraph.md for the agent; agents then query with the CLI:
    codegraph callers|impact|context|query ... -p <worktree>

    python cg.py prepare <worktree> --project-id 5401 [--clone-dir DIR] [--seed DIR]
    python cg.py analyze <worktree> --base <sha> --head <sha> [--title "MR title"] [--out FILE]
    python cg.py status <worktree>
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

import probe_common as pc
import project_config

DB_FILES = ("codegraph.db", "codegraph.db-wal", "codegraph.db-shm")
CODE_KINDS = ("method", "function", "constructor")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _cmd() -> list:
    """argv prefix for codegraph, or [] if not installed.

    Windows npm installs a `codegraph.cmd` shim: subprocess cannot run it without a shell, and
    running it through cmd.exe would re-parse arguments (MR titles!) — command injection. So
    we call node on the script the shim points at."""
    found = shutil.which("codegraph")
    if not found:
        return []
    if os.path.splitext(found)[1].lower() not in (".cmd", ".bat"):
        return [found]
    try:
        with open(found, encoding="utf-8", errors="replace") as f:
            m = re.search(r'"%dp0%\\([^"]+?\.js)"', f.read())
    except OSError:
        return []
    if not m:
        return []
    base = os.path.dirname(found)
    script = os.path.normpath(os.path.join(base, m.group(1)))
    node = os.path.normpath(os.path.join(base, "node.exe"))
    node = node if os.path.isfile(node) else shutil.which("node")
    return [node, script] if node and os.path.isfile(script) else []


def _env() -> dict:
    # code is company code: no usage telemetry, whatever the user-level codegraph setting is
    return {**os.environ, "CODEGRAPH_TELEMETRY": "0", "DO_NOT_TRACK": "1"}


def available() -> bool:
    return bool(_cmd())


def _run(args, cwd=None, timeout=120, input=None):
    cmd = _cmd()
    if not cmd:
        raise FileNotFoundError("codegraph not installed")
    return subprocess.run([*cmd, *args], cwd=cwd, capture_output=True, text=True, input=input,
                          encoding="utf-8", errors="replace", timeout=timeout, env=_env(),
                          stdin=None if input is not None else subprocess.DEVNULL)


def _exclude_index(worktree: str) -> None:
    """Keep `.codegraph/` (hundreds of MB) out of `git add -A` in this worktree and its siblings."""
    try:
        common = subprocess.run(["git", "-C", worktree, "rev-parse", "--git-common-dir"], capture_output=True,
                                text=True, timeout=30).stdout.strip()
        if not common:
            return
        path = os.path.join(common if os.path.isabs(common) else os.path.join(worktree, common), "info", "exclude")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cur = open(path, encoding="utf-8", errors="replace").read() if os.path.isfile(path) else ""
        if ".codegraph/" not in cur.split():
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if cur.endswith("\n") or not cur else "\n") + ".codegraph/\n")
    except (OSError, subprocess.SubprocessError):
        pass


# Directory names codegraph skips by default (dependency / build / report dirs) even when git tracks code
# in them — e.g. etask `module/reporting/coverage/*.java` (07/12/2026 etask!2139: "index incomplete: 2 missing").
# A `!name/` line in .git/info/exclude is codegraph's documented opt-in; for git itself a negation there can
# only undo info/exclude or core.excludesFile patterns, never a repo .gitignore.
DEFAULT_SKIPPED_DIRS = ("coverage", "build", "dist", "target", "vendor", "out", "bin", "obj", "tmp", "temp",
                        "venv", ".venv", "env", "Pods", "__pycache__", "generated", "gen", "lib", "libs")


def _info_exclude_path(worktree: str) -> str:
    common = subprocess.run(["git", "-C", worktree, "rev-parse", "--git-common-dir"], capture_output=True,
                            text=True, timeout=30).stdout.strip()
    if not common:
        return ""
    return os.path.join(common if os.path.isabs(common) else os.path.join(worktree, common), "info", "exclude")


def _reinclude_dirs(worktree: str, names) -> list:
    """Append `!name/` for each directory name (idempotent). Returns the names newly added."""
    names = sorted({n for n in names if n and n not in (".git", ".codegraph", "node_modules")})
    if not names:
        return []
    try:
        path = _info_exclude_path(worktree)
        if not path:
            return []
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cur = open(path, encoding="utf-8", errors="replace").read() if os.path.isfile(path) else ""
        have = set(cur.split())
        add = [n for n in names if f"!{n}/" not in have]
        if add:
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if cur.endswith("\n") or not cur else "\n") + "".join(f"!{n}/\n" for n in add))
        return add
    except (OSError, subprocess.SubprocessError):
        return []


def _dir_names(files) -> set:
    return {part for f in files for part in f.replace("\\", "/").split("/")[:-1]}


def _seed_store(project_id, branch: str = "") -> str:
    """One seed per (project, target branch): branches that differ a lot (etask merge/rfc vs
    merge/rfc-into-vitess) would otherwise re-index every differing file each time they alternate."""
    name = str(project_id) + (("@" + re.sub(r"[^A-Za-z0-9_.-]", "_", branch)) if branch else "")
    return os.path.join(project_config._work_dir(), "cache", "codegraph-seeds", name)


def _has_db(d: str) -> bool:
    return bool(d) and os.path.isfile(os.path.join(d, "codegraph.db"))


def find_seed(project_id, clone_dir: str = "", seed: str = "", branch: str = "") -> str:
    reg = {}
    for p in _registry().values():
        if isinstance(p, dict) and str(p.get("gitlab_project_id")) == str(project_id):
            reg = p
            break
    for cand in (seed and os.path.join(os.path.expanduser(seed), ".codegraph"),
                 branch and _seed_store(project_id, branch),
                 _seed_store(project_id),             # a branch's first run starts from the project seed
                 clone_dir and os.path.join(clone_dir, ".codegraph"),
                 reg.get("clone_dir") and os.path.join(reg["clone_dir"], ".codegraph"),
                 reg.get("codegraph_seed") and os.path.join(os.path.expanduser(reg["codegraph_seed"]), ".codegraph")):
        if cand and _has_db(cand):
            return cand
    return ""


def _registry() -> dict:
    try:
        with open(os.path.join(project_config._work_dir(), "projects.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _copy_db(src: str, dst: str) -> None:
    os.makedirs(dst, exist_ok=True)
    for n in DB_FILES:
        s = os.path.join(src, n)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(dst, n))


def save_seed(worktree: str, project_id, branch: str = "") -> bool:
    """Snapshot the worktree's (synced) index as the (project, branch) seed, atomically."""
    src = os.path.join(worktree, ".codegraph")
    if not _has_db(src):
        return False
    store = _seed_store(project_id, branch)
    tmp = store + f".tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    _run(["sync", "-q"], cwd=worktree, timeout=120)          # flush WAL state before copying
    _copy_db(src, tmp)
    old = store + f".old-{os.getpid()}"
    if os.path.isdir(store):
        os.replace(store, old)
    os.replace(tmp, store)
    shutil.rmtree(old, ignore_errors=True)
    return True


def prepare(worktree: str, project_id, clone_dir: str = "", seed: str = "", branch: str = "",
            sync_timeout: int = 0) -> dict:
    """branch = the MR's target branch: the seed is read from / saved to that branch's own slot.
    sync_timeout: seconds for the seed sync (default CODEGRAPH_SYNC_TIMEOUT or 300)."""
    if not available():
        return {"status": "unavailable", "hint": "install codegraph to get impact analysis"}
    t0 = time.time()
    local = os.path.join(worktree, ".codegraph")
    src = "" if _has_db(local) else find_seed(project_id, clone_dir, seed, branch)
    _exclude_index(worktree)
    try:
        if src:
            _copy_db(src, local)
            p = _run(["sync", "-q"], cwd=worktree,
                     timeout=sync_timeout or int(os.environ.get("CODEGRAPH_SYNC_TIMEOUT", "300")))
            mode = "seed+sync"
        elif _has_db(local):
            p = _run(["sync", "-q"], cwd=worktree, timeout=300)
            mode = "sync"
        else:
            p = _run(["init"], cwd=worktree, timeout=int(os.environ.get("CODEGRAPH_INIT_TIMEOUT", "600")))
            mode = "init"
    except subprocess.TimeoutExpired:
        shutil.rmtree(local, ignore_errors=True)             # never leave a half-built index behind
        return {"status": "timeout", "seconds": round(time.time() - t0, 1)}
    except OSError as e:                                     # review must go on without the graph
        return {"status": "unavailable", "message": str(e)[:200]}
    if p.returncode != 0 or not _has_db(local):
        return {"status": "error", "message": (p.stderr or p.stdout).strip()[-300:]}
    saved = save_seed(worktree, project_id, branch)
    return {"status": "ready", "mode": mode, "seed": src or None, "seed_saved": saved,
            "seconds": round(time.time() - t0, 1)}


# --------------------------------------------------------------------------- diff analysis

def _hunks(worktree: str, base: str, head: str) -> dict:
    if not (_SHA.match(base or "") and _SHA.match(head or "")):
        return {}
    out = subprocess.run(["git", "-C", worktree, "diff", "-U0", "-M", base, head, "--"], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=120).stdout
    ranges, f = {}, None
    for ln in out.splitlines():
        if ln.startswith("+++ "):
            f = None if ln.endswith("/dev/null") else ln[6:]
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", ln)
        if m and f:
            start, n = int(m[1]), int(m[2] if m[2] is not None else 1)
            ranges.setdefault(f, []).append((start, start + max(n, 1) - 1))
    return ranges


def changed_symbols(worktree: str, base: str, head: str, limit: int = 200) -> list:
    db = os.path.join(worktree, ".codegraph", "codegraph.db")
    ranges = _hunks(worktree, base, head)
    if not ranges or not os.path.isfile(db):
        return []
    syms, seen = [], set()
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        for f, rs in ranges.items():
            for a, b in rs:
                for kind, name, qn, s, e in con.execute(
                        "select kind, name, qualified_name, start_line, end_line from nodes "
                        f"where file_path=? and kind in ({','.join('?' * len(CODE_KINDS))}) "
                        "and start_line<=? and end_line>=?", (f, *CODE_KINDS, b, a)):
                    if qn not in seen:
                        seen.add(qn)
                        syms.append({"kind": kind, "name": name, "qualified": qn, "file": f, "lines": [s, e]})
        con.close()
    except sqlite3.Error:
        return []                                          # index schema changed: degrade, don't fail
    return syms[:limit]


def external_callers(worktree: str, syms: list, changed_files: set, per_symbol: int = 10, max_symbols: int = 25) -> list:
    out = []
    for s in syms[:max_symbols]:
        try:
            p = _run(["callers", s["qualified"], "-p", worktree, "-j", "-l", str(per_symbol * 2)], timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        try:
            data = json.loads(p.stdout or "[]")
        except ValueError:
            continue
        rows = data.get("callers", data) if isinstance(data, dict) else data
        ext = [{"name": r.get("name"), "file": r.get("filePath"), "line": r.get("startLine")}
               for r in rows if r.get("filePath") and r.get("filePath") not in changed_files][:per_symbol]
        if ext:
            out.append({"symbol": s["qualified"], "file": s["file"], "callers": ext})
    return out


def affected_tests(worktree: str, files: list) -> list:
    try:
        p = _run(["affected", "--stdin", "-j", "-p", worktree], input="\n".join(files), timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return []
    try:
        return (json.loads(p.stdout or "{}").get("affectedTests") or [])[:50]
    except ValueError:
        return []


# --------------------------------------------------------------------------- strict test selection

# a test file, any common stack (same spirit as verify/ladder.PROTECTED, which also covers build config)
TEST_RX = re.compile(r"(^|/)src/(test|it|integration-?test)/|(^|/)(tests?|__tests__)/|"
                     r"(Test|Tests|IT)\.(java|kt|scala|groovy)$|(^|/)test_[^/]*\.py$|_test\.(py|go|rb|rs)$|"
                     r"\.(spec|test)\.[cm]?[jt]sx?$", re.I)
CODE_EXT = (".java", ".kt", ".scala", ".groovy", ".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rb", ".rs")


class SelectorError(Exception):
    """The selector could not decide which tests matter — NEVER the same as "no test matters"."""


def _diff_names(worktree: str, base: str, head: str, filt: str) -> list:
    if not (_SHA.match(base or "") and _SHA.match(head or "")):
        raise SelectorError(f"not a commit sha: {base!r}..{head!r}")
    try:
        p = subprocess.run(["git", "-C", worktree, "diff", "-z", "--name-only", "--no-renames", f"--diff-filter={filt}",
                            base, head, "--"], capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        raise SelectorError(f"git diff failed: {e}")
    if p.returncode != 0:          # cg._hunks ignores this: a failed diff there looks like "nothing changed"
        raise SelectorError(f"git diff {base[:8]}..{head[:8]} exit {p.returncode}: "
                            f"{p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return sorted(f for f in p.stdout.decode("utf-8", "surrogateescape").split("\0") if f)


def changed_files(worktree: str, base: str, head: str) -> list:
    """Files that exist at `head` and differ from `base` (a rename = delete + add). Raises SelectorError."""
    return _diff_names(worktree, base, head, "d")


def deleted_files(worktree: str, base: str, head: str) -> list:
    return _diff_names(worktree, base, head, "D")


def _code_files(worktree: str) -> set:
    try:
        p = subprocess.run(["git", "-C", worktree, "ls-files", "-z"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise SelectorError(f"git ls-files failed: {e}")
    if p.returncode != 0:
        raise SelectorError(f"git ls-files exit {p.returncode}")
    return {f for f in p.stdout.decode("utf-8", "surrogateescape").split("\0") if f.lower().endswith(CODE_EXT)}


def _head(worktree: str) -> str:
    try:
        p = subprocess.run(["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise SelectorError(f"git rev-parse failed: {e}")
    if p.returncode != 0:
        raise SelectorError("git rev-parse HEAD failed")
    return p.stdout.strip()


def build_graph(worktree: str, out_db: str, timeout: int = 3600) -> dict:
    """A FULL index of the worktree's commit, copied to `out_db` and never synced afterwards.

    Why not a seed + `codegraph sync`: sync drops the incoming edges of every file it re-indexes (measured
    05/12 on etask: BackgroundJobServiceImplTest -> BackgroundJobServiceImpl, 7 edges before, 0 after a sync
    that touched the impl) — a synced index silently loses tests. The worktree must be clean; the result is
    checked complete (every tracked code file indexed with its sha256). Raises SelectorError."""
    import hashlib
    if not available():
        raise SelectorError("codegraph is not installed")
    commit = _head(worktree)
    st = subprocess.run(["git", "-C", worktree, "status", "--porcelain"], capture_output=True, text=True, timeout=120)
    if st.returncode != 0 or st.stdout.strip():
        raise SelectorError("worktree is not clean: the graph must be exactly one commit")
    local = os.path.join(worktree, ".codegraph")
    _exclude_index(worktree)
    code = _code_files(worktree)
    # tracked code under a dir codegraph skips by default: opt it back in BEFORE the (slow) index
    _reinclude_dirs(worktree, _dir_names(code) & set(DEFAULT_SKIPPED_DIRS))
    db = os.path.join(local, "codegraph.db")
    t0 = time.time()

    def index() -> dict:
        shutil.rmtree(local, ignore_errors=True)
        try:
            p = _run(["init"], cwd=worktree, timeout=timeout)
        except subprocess.TimeoutExpired:
            shutil.rmtree(local, ignore_errors=True)
            raise SelectorError(f"codegraph init timed out after {timeout}s")
        except OSError as e:
            raise SelectorError(f"codegraph init failed: {e}")
        if p.returncode != 0 or not _has_db(local):
            raise SelectorError(f"codegraph init exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}")
        try:
            con = sqlite3.connect(db, timeout=30)
            con.execute("pragma wal_checkpoint(TRUNCATE)")          # one self-contained file to copy
            got = {q: h for q, h in con.execute("select path, content_hash from files")
                   if q.lower().endswith(CODE_EXT)}
            con.close()
        except sqlite3.Error as e:
            raise SelectorError(f"index unreadable: {e}")
        return got

    # codegraph (0.9.x) reads negations only from the root .gitignore, not .git/info/exclude: mirror the
    # opt-ins there for the duration of the index, then put .gitignore back byte for byte (10/12: etask
    # module/reporting/coverage/ was always skipped -> autofix stopped "index incomplete").
    gi = os.path.join(worktree, ".gitignore")
    gi_orig = open(gi, "rb").read() if os.path.isfile(gi) else None

    def negate(names) -> None:
        names = sorted({n for n in names if n and n not in (".git", ".codegraph", "node_modules")})
        if not names:
            return
        cur = open(gi, encoding="utf-8", errors="replace").read() if os.path.isfile(gi) else ""
        add = [n for n in names if f"!{n}/" not in cur.split()]
        if add:
            with open(gi, "a", encoding="utf-8") as f:
                f.write(("" if cur.endswith("\n") or not cur else "\n") + "".join(f"!{n}/\n" for n in add))

    try:
        negate(_dir_names(code) & set(DEFAULT_SKIPPED_DIRS))
        idx = index()
        missing = sorted(code - set(idx))
        # a skip rule not in DEFAULT_SKIPPED_DIRS: opt the missing files' directories in and index ONCE more
        if missing and _reinclude_dirs(worktree, _dir_names(missing)):
            negate(_dir_names(missing))
            idx = index()
    finally:
        if gi_orig is None:
            if os.path.isfile(gi):
                os.remove(gi)
        else:
            with open(gi, "wb") as f:
                f.write(gi_orig)
    missing, extra = sorted(code - set(idx)), sorted(set(idx) - code)
    if missing or extra:
        raise SelectorError(f"index incomplete: {len(missing)} missing {missing[:3]}, {len(extra)} extra {extra[:3]}")
    for f in sorted(code):
        with open(os.path.join(worktree, f), "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != idx[f]:
                raise SelectorError(f"index does not match {f}")
    if _head(worktree) != commit:
        raise SelectorError("HEAD moved while indexing")
    os.makedirs(os.path.dirname(out_db) or ".", exist_ok=True)
    tmp = out_db + f".tmp-{os.getpid()}"
    shutil.copy2(db, tmp)
    os.replace(tmp, out_db)
    shutil.rmtree(local, ignore_errors=True)
    return {"commit": commit, "db": out_db, "files": len(code), "seconds": round(time.time() - t0, 1)}


JVM_EXT = (".java", ".kt", ".scala", ".groovy")
# a JVM file under the test tree is a RUNNABLE test only if it declares cases; a factory / fixture / abstract
# base (etask TestTaskSchedulingUseCaseFactory, 07/12/2026 !2084) runs nothing when named in -Dtest — it is
# a support file: walk THROUGH it to the tests that use it, never select it
_JVM_CASE_RX = re.compile(r"@(?:org\.junit\.(?:jupiter\.api\.|jupiter\.params\.)?)?"
                          r"(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate)\b"
                          r"|\bextends\s+(?:junit\.framework\.)?TestCase\b|\bextends\s+\w*Specification\b")
_ABSTRACT_RX = re.compile(r"^\s*(?:public\s+|protected\s+)?abstract\s+class\s", re.M)


def runnable_test(worktree: str, f: str) -> bool:
    """A test-tree file a test runner would execute (non-JVM: by name, as before)."""
    if not f.lower().endswith(JVM_EXT):
        return True
    try:
        with open(os.path.join(worktree, f), encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    return bool(_JVM_CASE_RX.search(text)) and not _ABSTRACT_RX.search(text)


def select_tests(worktree: str, graph_db: str, graph_commit: str, head: str, depth: int = 2, cap: int = 300,
                 also_since: str = "") -> dict:
    """Tests that depend on what changed in graph_commit..head, read from a FULL graph of graph_commit
    (build_graph). Everything changed since the graph's commit counts as changed, so an older complete graph
    gives a superset (never fewer tests); deleted files are still nodes there, so their dependents are found.
    Any edge kind (calls / references / instantiates / imports — `codegraph affected` 0.9.x follows imports
    only), up to `depth` hops through production and test-support files (runnable_test).

    {"files": [...], "tests": [...], "hops": n} — or raises SelectorError: no graph, worktree not at head, a git
    or sqlite error, or more than `cap` tests (never silently cut).
    "tests": [] means the graph ran and found none."""
    if not os.path.isfile(graph_db):
        raise SelectorError(f"no graph at {graph_db}")
    if _head(worktree) != head:
        raise SelectorError(f"worktree is not at {head[:10]}")
    files = set(changed_files(worktree, graph_commit, head)) | set(deleted_files(worktree, graph_commit, head))
    if also_since and also_since != graph_commit:
        # this round's own changes: one that restores a file to its graph-commit content cancels out of the
        # net graph_commit..head diff, yet it changed code that tests depend on
        files |= set(changed_files(worktree, also_since, head)) | set(deleted_files(worktree, also_since, head))
    files = sorted(files)
    in_tests = lambda f: bool(TEST_RX.search(f)) and f.lower().endswith(CODE_EXT)   # noqa: E731
    run = {}

    def is_test(f):
        if f not in run:
            run[f] = in_tests(f) and os.path.isfile(os.path.join(worktree, f)) and runnable_test(worktree, f)
        return run[f]

    walk = lambda f: not TEST_RX.search(f) or (in_tests(f) and not is_test(f))   # noqa: E731 — prod or support
    # a file added after the graph has no node: whoever uses it was changed too (it did not exist before),
    # and those changed files are in `files` — their dependents are found through the graph
    try:
        con = sqlite3.connect(f"file:{graph_db}?mode=ro", uri=True, timeout=10)
        try:
            tests = {f for f in files if is_test(f)}
            seen, frontier, hops = set(files), [f for f in files if walk(f)], 0
            while frontier and hops < depth:
                hops += 1
                nxt = set()
                for k in range(0, len(frontier), 400):
                    chunk = frontier[k:k + 400]
                    q = ("select distinct s.file_path from edges e join nodes t on t.id=e.target "
                         "join nodes s on s.id=e.source where t.file_path in (%s) and s.file_path<>t.file_path"
                         % ",".join("?" * len(chunk)))
                    nxt.update(r[0] for r in con.execute(q, chunk) if r[0])
                nxt -= seen
                seen |= nxt
                tests |= {f for f in nxt if is_test(f)}
                frontier = sorted(f for f in nxt if walk(f))
                if len(tests) > cap:
                    raise SelectorError(f"more than {cap} tests depend on the change (not cut silently)")
        finally:
            con.close()
    except sqlite3.Error as e:
        raise SelectorError(f"graph unreadable: {e}")
    return {"files": files, "tests": sorted(tests), "hops": hops}


def analyze(worktree: str, base: str, head: str, title: str = "", out: str = "") -> dict:
    if not _has_db(os.path.join(worktree, ".codegraph")):
        return {"status": "no-index"}
    files = sorted(_hunks(worktree, base, head))
    syms = changed_symbols(worktree, base, head)
    callers = external_callers(worktree, syms, set(files))
    tests = affected_tests(worktree, files)
    ctx = ""
    if title:   # `--` : an MR title starting with "-" must not be read as an option
        try:
            p = _run(["context", "-p", worktree, "-n", "20", "--", title], timeout=90)
            ctx = (p.stdout or "")[:6000] if p.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            ctx = ""
    res = {"status": "ready", "changed_files": len(files), "changed_methods": len(syms),
           "methods_with_external_callers": len(callers), "affected_tests": tests,
           "external_callers": callers}
    if out:
        lines = [f"# Codegraph — impact of {base[:8]}..{head[:8]}", "",
                 f"- {len(files)} file thay đổi · {len(syms)} method bị sửa · "
                 f"{len(callers)} method có nơi gọi NGOÀI diff (kiểm tra hợp đồng/hành vi ở đó)", ""]
        if callers:
            lines.append("## Nơi gọi ngoài diff (static graph — Spring/reflection có thể thiếu)")
            for c in callers:
                lines.append(f"- `{c['symbol']}` ({c['file']})")
                lines += [f"  - {x['file']}:{x['line']} `{x['name']}`" for x in c["callers"]]
            lines.append("")
        if tests:
            lines += ["## Test bị ảnh hưởng (chạy những test này)", *[f"- {t}" for t in tests], ""]
        if syms:
            lines += ["## Method bị sửa", *[f"- `{s['qualified']}` {s['file']}:{s['lines'][0]}-{s['lines'][1]}"
                                           for s in syms[:60]], ""]
        if ctx:
            lines += ["## Ngữ cảnh (codegraph context)", ctx]
        lines += ["", f"Truy vấn thêm: `codegraph callers|impact|query <symbol> -p {worktree}`"]
        with open(out, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        res["report"] = out
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cg.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("worktree")
    p.add_argument("--project-id", required=True)
    p.add_argument("--clone-dir", default="")
    p.add_argument("--seed", default="")
    p.add_argument("--branch", default="", help="target branch: use / save that branch's own seed")
    p = sub.add_parser("analyze")
    p.add_argument("worktree")
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--out", default="")
    p = sub.add_parser("status")
    p.add_argument("worktree")
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        out = prepare(a.worktree, a.project_id, a.clone_dir, a.seed, a.branch)
    elif a.cmd == "analyze":
        out = analyze(a.worktree, a.base, a.head, a.title, a.out)
    else:
        out = {"indexed": _has_db(os.path.join(a.worktree, ".codegraph")), "codegraph": available()}
    return pc.emit(out)


if __name__ == "__main__":
    sys.exit(main())
