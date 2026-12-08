#!/usr/bin/env python3
"""SessionStart hook: inject the steward ledger's open items of the project the session runs in
(docs/design/repo-steward.md §4.0). Read-only; never blocks or fails a session — any problem = no output.

The project comes from the session cwd (a registry clone / worktree); a cwd that is not a project
(e.g. the toolkit root) prints a one-line summary of every project with open items instead.
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    try:
        ev = json.load(sys.stdin)
    except (ValueError, OSError):
        ev = {}
    cwd = ev.get("cwd") or os.getcwd()
    try:
        import runpy
        runpy.run_path(os.path.join(ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
        sys.path.insert(0, os.path.join(ROOT, ".claude", "skills", "dev-automation", "tools"))
        from agent_skill_toolkit.workflows.steward import ledger as L
        import project_config
        project = project_config.project_from_cwd(cwd)
        if project:
            text = L.open_context(project)
        else:
            with L.Ledger(read_only=True) as lg:
                rows = lg.summary()["rows"]
                n_dec = lg.summary()["open_decisions"]
            per = {}
            for r in rows:
                if r["status"] in L.OPEN:
                    per[r["project"]] = per.get(r["project"], 0) + r["n"]
            text = ("Sổ steward: " + ", ".join(f"{p} {n} việc mở" for p, n in sorted(per.items()))
                    + f"; {n_dec} quyết định chờ. Xem: `python agentkit.py issues list`.") if per or n_dec else ""
    except Exception:  # noqa: BLE001 — a hook must never break the session
        return 0
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
