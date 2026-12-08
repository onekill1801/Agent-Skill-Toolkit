#!/usr/bin/env python3
"""Evidence for serious findings (pstack "interrogate", adapted): a blocker / major finding must carry proof the
machine can check, or a human decides before it is posted. Unproven findings are NOT dropped (asymmetric
verifier, memory ocr-review-adoption: keep severity, missing evidence -> human).

Flag REVIEW_EVIDENCE = off (default) | shadow | on — READ AT PREPARE and pinned on the job (evidence_mode +
evidence_require), like REVIEW_COVERAGE: flipping the flag never changes the verdict of a review half-way.
  off    : nothing changes (no job key, no ws.json key, same validate / rules / prompt)
  shadow : the prompt asks for evidence; validate / rules / the approval preview REPORT problems only
  on     : malformed evidence or a quote not found in the code = validation error;
           a finding without enough evidence = "unproven" -> blocks auto-post (a human approves)

REVIEW_EVIDENCE_REQUIRE (pinned too) = "<severity>:<kind>,..."  default "blocker:run,major:quote".
Kinds are ordered quote < run: a finding needs at least one evidence item of the required kind or stronger
that passes its check. Severities not listed need nothing (evidence given there is still shape-checked).

review.json finding "evidence": [ ... ]   (one object is accepted too)
  {"kind": "quote", "text": "verbatim code", "file": "path (default: the finding's)",
   "line": N (default: the finding's), "side": "new|old (default: the finding's)"}
      checked by the MACHINE: `git show <head|base>:<file>` must contain the text as consecutive lines
      (whitespace-insensitive per line), starting within REVIEW_EVIDENCE_QUOTE_WINDOW lines of `line` when given.
  {"kind": "run", "cmd": "exact command", "exit": N, "output": "what it printed (excerpt)",
   "expect": "what the intent requires instead"}      (exit is required)
      a run the reviewer did in the worktree. Shape-checked only: status "claimed" (not re-run yet).

The evidence is not posted to GitLab (the comment text is unchanged), so it is not part of the approval hash.
"""

import os
import re
import subprocess

import review_common as rc

MODES = ("off", "shadow", "on")
KINDS = ("quote", "run")                 # ordered: weakest first
DEFAULT_REQUIRE = "blocker:run,major:quote"
MIN_QUOTE_CHARS = 8                      # "}" or "return;" proves nothing
MAX_CMD = 500
MAX_OUTPUT = 4000


def mode() -> str:
    """The flag NOW — only prepare reads it; everything after prepare uses job_mode()."""
    m = (rc.config.get("REVIEW_EVIDENCE", "off") or "off").strip().lower()
    return m if m in MODES else "off"


def parse_require(text: str) -> dict:
    """"blocker:run,major:quote" -> {"blocker": "run", "major": "quote"}; bad parts are ignored."""
    out = {}
    for part in (text or "").split(","):
        sev, _, kind = part.strip().partition(":")
        sev, kind = sev.strip().lower(), kind.strip().lower()
        if sev and kind in KINDS:
            out[sev] = kind
    return out


def require_now() -> str:
    raw = rc.config.get("REVIEW_EVIDENCE_REQUIRE", "") or DEFAULT_REQUIRE
    req = parse_require(raw) or parse_require(DEFAULT_REQUIRE)
    return ",".join(f"{s}:{k}" for s, k in req.items())


def pin() -> dict:
    """What prepare stores on the job ({} = off: no key at all)."""
    m = mode()
    return {} if m == "off" else {"evidence_mode": m, "evidence_require": require_now()}


def job_mode(job: dict) -> str:
    m = job.get("evidence_mode")
    return m if m in ("shadow", "on") else "off"


def job_require(job: dict) -> dict:
    return parse_require(job.get("evidence_require") or "") or parse_require(DEFAULT_REQUIRE)


def window() -> int:
    return max(0, rc.cfg_int("REVIEW_EVIDENCE_QUOTE_WINDOW", 10))


# --------------------------------------------------------------------------- quote check

def _norm(line: str) -> str:
    return " ".join(line.split())


def find_quote(content: str, quote: str, line=None, win: int = 10) -> bool:
    """True when the quote's non-blank lines appear as consecutive lines of content (whitespace-insensitive),
    starting within `win` lines of `line` (1-based) when line is given."""
    want = [_norm(x) for x in quote.splitlines() if x.strip()]
    if not want:
        return False
    have = [_norm(x) for x in content.splitlines()]
    n = len(want)
    lo, hi = 0, len(have) - n
    if isinstance(line, int) and line > 0:
        lo, hi = max(lo, line - 1 - win - (n - 1)), min(hi, line - 1 + win)
    for i in range(lo, hi + 1):
        if have[i:i + n] == want:
            return True
    return False


def _blob(worktree: str, sha: str, path: str):
    """File content at a commit (never the working files: the reviewer may write repro tests there)."""
    if not (worktree and sha and path) or not os.path.isdir(worktree):
        return None
    try:
        p = subprocess.run(["git", "-C", worktree, "show", f"{sha}:{path}"], capture_output=True,
                           timeout=30, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):     # ValueError: NUL in the path
        return None
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None


# --------------------------------------------------------------------------- check

def _items(f: dict):
    ev = f.get("evidence")
    if ev is None:
        return [], None
    if isinstance(ev, dict):
        ev = [ev]
    if not isinstance(ev, list):
        return [], "evidence must be a list of objects"
    return ev, None


def _str_ok(x, limit: int) -> bool:
    return isinstance(x, str) and x.strip() != "" and len(x) <= limit


def check(job: dict, review: dict, reader=None) -> dict:
    """{"errors": [...], "unproven": [...], "proven": [...]} — never raises on malformed input.
    errors   = evidence that is malformed, or a quote the code does not contain (the reviewer can fix it)
    unproven = findings whose severity needs evidence and have none that passes
    reader(sha, path) -> text|None reads a file at a commit (default: git show in the job's worktree)."""
    refs = job.get("diff_refs") or {}
    head = refs.get("head_sha") or job.get("head_sha") or ""
    base = refs.get("base_sha") or ""
    wt = job.get("worktree") or ""
    reader = reader or (lambda sha, path: _blob(wt, sha, path))
    cache = {}

    def read(sha, path):
        if (sha, path) not in cache:
            cache[(sha, path)] = reader(sha, path)
        return cache[(sha, path)]

    need = job_require(job)
    win = window()
    errs, unproven, proven = [], [], []
    findings = review.get("findings") if isinstance(review, dict) else None
    for i, f in enumerate(findings if isinstance(findings, list) else []):
        if not isinstance(f, dict):
            continue
        items, err = _items(f)
        if err:
            errs.append(f"findings[{i}].{err}")
        best, why = -1, "no evidence"
        for j, ev in enumerate(items):
            at = f"findings[{i}].evidence[{j}]"
            if not isinstance(ev, dict) or ev.get("kind") not in KINDS:
                errs.append(f"{at} must be an object with kind {KINDS}")
                continue
            if ev["kind"] == "quote":
                text = ev.get("text")
                path = ev.get("file") if ev.get("file") is not None else f.get("file")
                line = ev.get("line") if ev.get("line") is not None else f.get("line")
                side = ev.get("side") or f.get("side") or "new"
                if not _str_ok(text, MAX_OUTPUT) or len("".join(text.split())) < MIN_QUOTE_CHARS:
                    errs.append(f"{at}.text must be verbatim code of at least {MIN_QUOTE_CHARS} non-space chars")
                    continue
                if not _str_ok(path, 1000) or "\x00" in path:
                    errs.append(f"{at} needs a file (or the finding's file)")
                    continue
                if line is not None and not isinstance(line, int):
                    errs.append(f"{at}.line must be an integer")
                    continue
                if side not in ("new", "old"):
                    errs.append(f"{at}.side must be new|old")
                    continue
                content = read(head if side == "new" else base, path)
                if content is None:
                    why = f"cannot read {path} at {'head' if side == 'new' else 'base'}"
                    continue
                if not find_quote(content, text, line, win):
                    where = f" near line {line}" if isinstance(line, int) else ""
                    errs.append(f"{at}: quote not found in {path}{where} at "
                                f"{'head' if side == 'new' else 'base'} — copy the code exactly")
                    continue
                best = max(best, KINDS.index("quote"))
            else:
                bad = [k for k, lim in (("cmd", MAX_CMD), ("output", MAX_OUTPUT), ("expect", 1000))
                       if not _str_ok(ev.get(k), lim)]
                if not isinstance(ev.get("exit"), int) or isinstance(ev.get("exit"), bool):
                    bad.append("exit")                    # the exit code is part of what was observed
                if bad:
                    errs.append(f"{at} (run) needs non-empty {', '.join(bad)} "
                                f"(cmd <= {MAX_CMD}, output <= {MAX_OUTPUT} chars, exit = integer)")
                    continue
                best = max(best, KINDS.index("run"))
        sev = f.get("severity")
        want = need.get(sev) if isinstance(sev, str) else None   # a bad severity is validate's own error
        if best >= 0:
            proven.append({"i": i, "kind": KINDS[best]})
        if want and best < KINDS.index(want):
            if best >= 0:
                why = f"has {KINDS[best]}, needs {want}"
            unproven.append({"i": i, "severity": f.get("severity"), "title": str(f.get("title") or "")[:80],
                             "needs": want, "why": why})
    return {"errors": errs, "unproven": unproven, "proven": proven}


def evaluate(job: dict, review: dict, reader=None) -> dict:
    """{"mode", "active", "require", "errors", "unproven", "proven"} on the job's PINNED mode."""
    m = job_mode(job)
    base = {"mode": m, "active": m != "off", "require": {}, "errors": [], "unproven": [], "proven": []}
    if m == "off":
        return base
    return {**base, "require": job_require(job), **check(job, review, reader)}


def summary_line(ev: dict) -> str:
    if not ev.get("active"):
        return ""
    if ev["errors"]:
        return f"⚠️ Bằng chứng: {len(ev['errors'])} lỗi (quote không khớp code / sai định dạng)"
    if ev["unproven"]:
        return "🔎 Bằng chứng: chưa chứng minh " + "; ".join(
            f"#{u['i'] + 1} {u['severity']} ({u['why']})" for u in ev["unproven"][:5])
    n = len(ev["proven"])
    return f"🔎 Bằng chứng: đủ ({n} finding có bằng chứng)" if n else "🔎 Bằng chứng: không có finding cần chứng minh"
