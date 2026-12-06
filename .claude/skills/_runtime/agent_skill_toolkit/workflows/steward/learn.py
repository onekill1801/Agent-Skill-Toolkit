"""The learning loop (toolkit#I-32mcd, repo-steward §14): every HUMAN correction of an agent's work in the
ledger becomes a feedback record (work/feedback/<project>.jsonl, the schema of dev-automation/feedback.py),
so `feedback.py recall` — and the steward's own analysis prompt — sees it next time.

Harvested (only events whose `by` is a verified human label `human:*`):
    close / wontfix with not_a_bug | duplicate on an agent-made item   -> rejected   (stage detect)
    severity changed on an agent-made item                              -> overridden (stage triage)
    forced status move                                                  -> overridden (stage status)
    [Làm] again after the steward said needs_human                      -> overridden (stage analyze)
    a steward MR merged / closed by a human (shadow outcome)            -> approved / rejected (stage merge)
A cursor (last event seq) makes it incremental; each record carries the event uuid, so a re-run never
duplicates.
"""

import json
import os
import time

from agent_skill_toolkit.core import paths

from . import ledger as L


def cursor_path() -> str:
    return os.path.join(paths.work_dir(), "steward", "learn.cursor")


def feedback_path(project: str) -> str:
    safe = "".join(c for c in str(project) if c.isalnum() or c in "-_.") or "default"
    return os.path.join(paths.work_dir(), "feedback", f"{safe}.jsonl")


def _rec(project, stage, action, correction, reason="", agent_output="", tags=(), uuid="", run_id=""):
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "run_id": run_id, "project": project,
            "stage": stage, "task_type": "steward", "tier": "", "agent_output": str(agent_output)[:2000],
            "human_action": action, "correction": str(correction)[:2000], "reason": str(reason)[:1000],
            "tags": [t for t in tags if t], "source_event": uuid}


def records_for(lg, ev: dict, item: dict, prev_status_events: list) -> list:
    """Feedback records for ONE ledger event (pure: tests call it directly)."""
    by = str(ev.get("by") or "")
    if not by.startswith("human:") or not item:
        return []
    d = ev.get("data") or {}
    agent_made = str(item.get("source") or "") not in ("", "dashboard", "session", "cli")   # detect, …
    rule = ":".join((item.get("fingerprint") or "").split(":")[2:3]) if item.get("fingerprint") else ""
    p, title, u = item["project"], item.get("title", ""), ev.get("uuid", "")
    out = []
    if ev["op"] == "status":
        if d.get("to") in L.TERMINAL and d.get("code") in ("not_a_bug", "duplicate") and agent_made:
            out.append(_rec(p, "detect", "rejected", f"báo nhầm ({d['code']}): {title}", d.get("reason", ""),
                            agent_output=item.get("fingerprint", ""), tags=["false_alarm", rule, d["code"]], uuid=u))
        elif d.get("forced"):
            out.append(_rec(p, "status", "overridden", f"ép {d.get('frm')} → {d.get('to')}: {title}",
                            d.get("reason", ""), tags=["forced"], uuid=u))
        if d.get("to") == "planned" and any((e.get("data") or {}).get("to") == "needs_human"
                                            and str(e.get("by", "")).startswith("agent:") for e in prev_status_events):
            out.append(_rec(p, "analyze", "overridden", f"người cho làm lại sau khi steward nói cần người: {title}",
                            d.get("reason", ""), tags=["retry_after_needs_human"], uuid=u))
    elif ev["op"] == "severity" and agent_made:
        out.append(_rec(p, "triage", "overridden", f"mức {d.get('frm')} → {d.get('to')}: {title}",
                        d.get("reason", ""), agent_output=d.get("frm", ""), tags=["severity", rule], uuid=u))
    return out


def shadow_records(rows: list) -> list:
    """steward.py follow_mr rows (work/metrics/toolkit/shadow.jsonl) -> merge-stage feedback."""
    out = []
    for r in rows:
        agree = bool(r.get("would_merge")) == (r.get("human") == "merged")
        out.append(_rec(str(r.get("item", "")).split("#")[0], "merge",
                        "approved" if r.get("human") == "merged" else "rejected",
                        f"MR !{r.get('mr')} {r.get('human')} bởi người; §6 shadow "
                        f"{'lẽ ra merge' if r.get('would_merge') else 'không merge'} ({'khớp' if agree else 'lệch'})",
                        "; ".join(r.get("reasons") or [])[:900], tags=["shadow", "agree" if agree else "disagree"],
                        uuid=f"shadow:{r.get('item')}:{r.get('mr')}"))
    return out


def _seen(project: str) -> set:
    try:
        with open(feedback_path(project), encoding="utf-8") as f:
            return {json.loads(x).get("source_event") for x in f if x.strip().startswith("{")}
    except (OSError, ValueError):
        return set()


def write(records: list) -> int:
    n, seen = 0, {}
    for r in records:
        p = r["project"] or "default"
        if p not in seen:
            seen[p] = _seen(p)
        if r.get("source_event") and r["source_event"] in seen[p]:
            continue
        path = feedback_path(p)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        seen[p].add(r.get("source_event"))
        n += 1
    return n


def harvest(path: str = "", shadow_file: str = "") -> dict:
    try:
        with open(cursor_path()) as f:
            cur = int(f.read().strip() or 0)
    except (OSError, ValueError):
        cur = 0
    recs, last = [], cur
    try:
        lg = L.Ledger(path, read_only=True)
    except FileNotFoundError:
        return {"records": 0}
    try:
        rows = lg.db.execute("select * from events where seq > ? and by like 'human:%' order by seq", (cur,)).fetchall()
        for r in rows:
            ev = dict(r)
            ev["data"] = json.loads(ev.get("data") or "{}")
            last = max(last, int(ev["seq"]))
            item = lg.get(ev.get("item_id")) if ev.get("item_id") else {}
            prev = [e for e in lg.events(ev["item_id"], limit=200) if e["op"] == "status" and e["seq"] < ev["seq"]] \
                if item else []
            recs += records_for(lg, ev, item, prev)
        mx = lg.db.execute("select max(seq) from events").fetchone()[0] or 0
        last = max(last, int(mx))
    finally:
        lg.close()
    from . import metrics as M
    srows = []
    try:
        with open(shadow_file or M.shadow_path(), encoding="utf-8") as f:
            srows = [json.loads(x) for x in f if x.strip()]
    except (OSError, ValueError):
        pass
    recs += shadow_records(srows)
    n = write(recs)
    os.makedirs(os.path.dirname(cursor_path()), exist_ok=True)
    with open(cursor_path(), "w") as f:
        f.write(str(last))
    return {"records": n, "cursor": last}


def recall(project: str, query: str, limit: int = 5) -> str:
    """Past human corrections for the analysis prompt (the newest relevant first), as DATA lines."""
    try:
        with open(feedback_path(project), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip().startswith("{")]
    except (OSError, ValueError):
        return ""
    q = {t for t in "".join(c.lower() if c.isalnum() else " " for c in query).split() if len(t) >= 3}

    def score(r):
        hay = " ".join(str(r.get(k, "")) for k in ("correction", "reason", "agent_output")).lower()
        return sum(1 for t in q if t in hay)
    best = sorted((r for r in rows if score(r) > 0), key=lambda r: (score(r), r.get("ts", "")), reverse=True)[:limit]
    return "\n".join(f"- [{r.get('stage')}/{r.get('human_action')}] {r.get('correction')}"
                     + (f" — {r['reason']}" if r.get("reason") else "") for r in best)
