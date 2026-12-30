#!/usr/bin/env python3
"""Steward ledger ⓪ — issues + features per project (docs/design/repo-steward.md §4.0). Local state only:
work/steward/ledger.db ($STEWARD_LEDGER). Nothing here talks to GitLab / Jenkins / a cluster.

    python issues.py add --title T [--project P] [--kind issue|feature] [--severity S1..S4] [--env dev|sandbox|prod]
                         [--fingerprint F] [--component C ...] [--evidence TEXT] [--ref '!2079' ...] [--source session]
    python issues.py list [--project P] [--status open|all|<s1,s2>] [--kind issue|feature] [--json]
    python issues.py show <id>
    python issues.py note <id> "text"                 python issues.py evidence <id> "text"
    python issues.py status <id> <to> [--reason R] [--code fixed|not_a_bug|duplicate|obsolete|handed_off|wontfix]
                                                     # agents: only allowed moves; a human (TTY) may force; close needs --code
    python issues.py severity <id> S2 [--reason R]
    python issues.py set <id> --field k=v ...        # owner, env, policy, branch, mrs/envs/... (JSON values ok)
    python issues.py link <a> <b> --rel same_root|blocks|related|duplicate   # agent: proposal; human: confirmed
    python issues.py ask <id> --question Q [--proposal P] [--option A --option B]   # -> "needs you" inbox
    python issues.py decisions [--all]               python issues.py answer <decision> <answer> [--reason R]  (human)
    python issues.py budget <id>                     python issues.py grant <id> <counter> <n> --reason R    (human)
    python issues.py import-outbox                   python issues.py whoami
    python issues.py backup [--keep 14] [--force]    # bản sao nhất quán: work/steward/backups/ + ledger.sync.db (secret_sync mang đi)
    python issues.py import-memory [--apply --only 1,4]   # draft items from work/memory/MEMORY.md open lines
    python issues.py context [--project P]           # what the SessionStart hook injects

--project is inferred from the current directory (a registry clone / worktree) when omitted.
On a machine that is not the ledger's writer, changes go to work/steward/outbox/ (imported by the writer).
"""

import argparse
import json
import os
import re
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import human, paths  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)

OPEN_MARK = re.compile(r"(chưa merge|chưa sửa|chưa code|chưa deploy|chưa chạy|chờ user|chờ trưởng|chờ devops|"
                       r"TODO MỞ|\bMỞ\b|OPEN:|còn mở|chưa xong)", re.I)


def _project(a) -> str:
    if getattr(a, "project", None):
        return a.project
    import project_config
    name = project_config.project_from_cwd()
    if not name:
        raise SystemExit(json.dumps({"error": True, "message": "--project missing and the current directory "
                                     "is not a registry clone/worktree"}, ensure_ascii=False))
    return name


def _by(human_only: bool = False, action: str = "") -> str:
    if human_only:
        human.require(action)
        return "human:cli"
    return "agent" if human.under_agent() else "cli"


def _out(obj) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    return 0


def _submit(op: dict) -> int:
    return _out(L.submit(op))


def _parse_field(s: str):
    k, sep, v = s.partition("=")
    if not sep:
        raise SystemExit(f"--field must be k=v: {s}")
    try:
        return k, json.loads(v)
    except ValueError:
        return k, v


def memory_drafts() -> list:
    p = os.path.join(paths.work_dir(), "memory", "MEMORY.md")
    try:
        with open(p, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        m = re.match(r"^- \[(?P<t>[^\]]+)\]\((?P<f>[^)]+)\) — (?P<body>.*)$", line)
        if not m or not OPEN_MARK.search(m["body"]):
            continue
        body = m["body"]
        proj = "etask" if re.search(r"etask|Vitess|!\d{4}", m["t"] + m["f"] + body[:80], re.I) else ""
        for name in ("notify-central", "econdrive", "eaccount", "ioc", "collabora", "ecategory"):
            if name in (m["f"] + m["t"]).lower():
                proj = name
        hits = [h.start() for h in OPEN_MARK.finditer(body)]
        snip = body[max(0, hits[0] - 120): hits[0] + 120] if hits else body[:240]
        out.append({"n": len(out) + 1, "project": proj or "?", "title": m["t"][:200], "memory": m["f"],
                    "open_text": snip.strip(), "fingerprint": "memory:" + m["f"]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="issues.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("--project")
    p.add_argument("--title", required=True)
    p.add_argument("--kind", default="issue", choices=L.KINDS)
    p.add_argument("--severity", default="S3", choices=L.SEVERITIES)
    p.add_argument("--env", default="", choices=L.ENVS)
    p.add_argument("--fingerprint", default="")
    p.add_argument("--component", action="append", default=[])
    p.add_argument("--evidence", default="")
    p.add_argument("--ref", action="append", default=[])
    p.add_argument("--source", default="session")
    p.add_argument("--policy", default="")
    p = sub.add_parser("list")
    p.add_argument("--project")
    p.add_argument("--status", default="open")
    p.add_argument("--kind", default="")
    p.add_argument("--json", action="store_true")
    p.add_argument("--limit", type=int, default=100)
    for name in ("show", "budget"):
        sub.add_parser(name).add_argument("id")
    for name in ("note", "evidence"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("text")
    p = sub.add_parser("status")
    p.add_argument("id")
    p.add_argument("to", choices=L.STATUSES)
    p.add_argument("--reason", default="")
    p.add_argument("--code", default="", choices=("",) + L.CLOSE_CODES, help="required to close: why it ended")
    p = sub.add_parser("severity")
    p.add_argument("id")
    p.add_argument("severity", choices=L.SEVERITIES)
    p.add_argument("--reason", default="")
    p = sub.add_parser("set")
    p.add_argument("id")
    p.add_argument("--field", action="append", required=True)
    p = sub.add_parser("link")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--rel", required=True, choices=L.LINK_RELS)
    p = sub.add_parser("ask")
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--question", required=True)
    p.add_argument("--proposal", default="")
    p.add_argument("--option", action="append", default=[])
    sub.add_parser("decisions").add_argument("--all", action="store_true")
    p = sub.add_parser("answer")
    p.add_argument("decision")
    p.add_argument("answer")
    p.add_argument("--reason", default="")
    p = sub.add_parser("grant")
    p.add_argument("id")
    p.add_argument("counter", choices=tuple(L.BUDGET_LIMITS))
    p.add_argument("n", type=int)
    p.add_argument("--reason", required=True)
    sub.add_parser("import-outbox")
    p = sub.add_parser("backup")
    p.add_argument("--keep", type=int, default=14)
    p.add_argument("--force", action="store_true")
    sub.add_parser("whoami")
    p = sub.add_parser("import-memory")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--only", default="")
    sub.add_parser("context").add_argument("--project")
    a = ap.parse_args(argv)

    try:
        if a.cmd == "add":
            op = L.new_op("add", _by(), project=_project(a), title=a.title, kind=a.kind, severity=a.severity,
                          env=a.env, fingerprint=a.fingerprint, source=a.source,
                          evidence=a.evidence or None, components=a.component or None, refs=a.ref or None,
                          policy=a.policy or None)
            op = {k: v for k, v in op.items() if v is not None}
            return _submit(op)
        if a.cmd == "list":
            st = None if a.status == "all" else (L.OPEN if a.status == "open" else a.status.split(","))
            with L.Ledger(read_only=True) as lg:
                rows = lg.list(a.project or "", status=st, kind=a.kind, limit=a.limit)
            if a.json:
                return _out(rows)
            for r in rows:
                print(f"{r['id']:<22} {r['severity']} {r['env'] or '-':<7} {r['status']:<11} {r['title'][:90]}")
            print(f"({len(rows)} item)")
            return 0
        if a.cmd == "show":
            with L.Ledger(read_only=True) as lg:
                return _out(lg.show(a.id))
        if a.cmd == "budget":
            with L.Ledger(read_only=True) as lg:
                return _out(lg.budget(lg.show(a.id)["item"]["root_id"]))
        if a.cmd in ("note", "evidence"):
            key = "text" if a.cmd == "note" else "evidence"
            return _submit(L.new_op(a.cmd, _by(), item_id=a.id, **{key: a.text}))
        if a.cmd == "status":
            by = _by()
            with L.Ledger(read_only=True) as lg:
                cur = lg.get(a.id).get("status")
            if cur and a.to not in L.TRANSITIONS.get(cur, ()):     # a forced move is a human decision
                by = _by(True, f"force {cur} → {a.to}")
            return _submit(L.new_op("status", by, item_id=a.id, to=a.to, reason=a.reason, code=a.code))
        if a.cmd == "severity":
            return _submit(L.new_op("severity", _by(), item_id=a.id, severity=a.severity, reason=a.reason))
        if a.cmd == "set":
            return _submit(L.new_op("set", _by(), item_id=a.id, fields=dict(_parse_field(f) for f in a.field)))
        if a.cmd == "link":
            return _submit(L.new_op("link", _by(), a=a.a, b=a.b, rel=a.rel))
        if a.cmd == "ask":
            return _submit(L.new_op("ask", _by(), item_id=a.id or None, question=a.question,
                                    proposal=a.proposal, options=a.option))
        if a.cmd == "decisions":
            with L.Ledger(read_only=True) as lg:
                return _out(lg.decisions(status="" if a.all else "open"))
        if a.cmd == "answer":
            return _submit(L.new_op("answer", _by(True, "answer a decision"), decision=a.decision,
                                    answer=a.answer, reason=a.reason))
        if a.cmd == "grant":
            by = _by(True, "grant budget")
            try:
                with L.Ledger() as lg:
                    return _out(lg.grant(a.id, a.counter, a.n, by, a.reason))
            except L.NotWriter as e:
                raise RuntimeError(f"grant must run on the ledger's writer machine — {e}") from e
        if a.cmd == "backup":
            return _out(L.backup(keep=a.keep, force=a.force))
        if a.cmd == "import-outbox":
            with L.Ledger() as lg:
                return _out(L.import_outbox(lg))
        if a.cmd == "whoami":
            try:
                with L.Ledger(read_only=True) as lg:
                    w = lg.writer()
            except FileNotFoundError:
                w = {"machine_id": "", "epoch": 0, "me": L.machine_id()}
            return _out({**w, "is_writer": (not w["machine_id"]) or w["machine_id"] == w["me"],
                         "ledger": L.ledger_path()})
        if a.cmd == "import-memory":
            drafts = memory_drafts()
            if not a.apply:
                d = os.path.join(paths.toolkit_root(), "temp", "steward")
                os.makedirs(d, exist_ok=True)
                f = os.path.join(d, "memory-import.json")
                with open(f, "w", encoding="utf-8") as fh:
                    json.dump(drafts, fh, ensure_ascii=False, indent=2)
                return _out({"drafts": len(drafts), "file": f,
                             "next": "xem file, rồi: issues.py import-memory --apply --only 1,3,..."})
            only = {int(x) for x in a.only.split(",") if x.strip()}
            if not only:
                raise SystemExit("--apply needs --only <n,...> (pick the drafts that are really open)")
            res = []
            for d in drafts:
                if d["n"] in only:
                    if d["project"] == "?":
                        res.append({"n": d["n"], "skipped": "project unknown — add it by hand with --project"})
                        continue
                    res.append(L.submit(L.new_op("add", _by(), project=d["project"], title=d["title"],
                                                 fingerprint=d["fingerprint"], source="memory",
                                                 evidence=d["open_text"], refs=[d["memory"]])))
            return _out(res)
        if a.cmd == "context":
            return print(L.open_context(_project(a))) or 0
    except FileNotFoundError:
        return _out({"error": True, "message": f"no ledger yet at {L.ledger_path()} — `issues.py add` creates it"})
    except (L.LedgerError, LookupError, RuntimeError, PermissionError) as e:
        print(json.dumps({"error": True, "message": str(e)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
