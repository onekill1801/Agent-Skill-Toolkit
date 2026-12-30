"""The toolkit measures ITSELF (docs/design/repo-steward.md §14, S1-M).

Plain code, no LLM: read what the toolkit already records, over a window, and turn it into numbers +
threshold alerts. Read-only on every source; the only writes are the snapshot file and (with alert=True)
`toolkit` items in the ledger — which then go through the normal ⓪ → ① flow like any project's issue.

Sources (each optional — a missing one is reported as "unmeasured", never as 0):
  ledger   work/steward/ledger.db       items / events / decisions  → flow, false alarms, reopen, human touch
  store    temp/toolkit.db              tasks / events / usage      → runs, failures, tokens, cost
  daemons  temp/daemon_health.jsonl     supervisor events           → fatal / transient / restarts
  feedback work/feedback/*.jsonl        human interventions logged  → is the learning loop used at all
"""

import datetime as dt
import glob
import json
import os
import sqlite3
import statistics
import time

from agent_skill_toolkit.core import paths

from . import ledger as L

DAY = 86400.0

# rule -> (title, check(metrics, previous) -> evidence text or None). Thresholds from §14.
MIN_SAMPLE = 5


def _ro(path: str):
    if not path or not os.path.isfile(path):
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _median(xs):
    return round(statistics.median(xs), 2) if xs else None


def _rate(n, d):
    return round(n / d, 3) if d else None


def store_path() -> str:
    return os.environ.get("TOOLKIT_STORE") or paths.state_path("toolkit.db")


def health_path() -> str:
    return os.path.join(paths.toolkit_root(), "temp", "daemon_health.jsonl")


def snapshot_dir() -> str:
    return os.path.join(paths.work_dir(), "metrics", "toolkit")


# ----------------------------------------------------------------------------- per source

def ledger_metrics(since: float, until: float, path: str = "") -> dict:
    db = _ro(path or L.ledger_path())
    if db is None:
        return {"measured": False}
    try:
        items = [dict(r) for r in db.execute("select * from items")]
        ev = [dict(r) for r in db.execute("select item_id, at, by, op, data from events where at>=? and at<?",
                                          (since, until))]
        all_status = [dict(r) for r in db.execute("select item_id, at, data from events where op='status'")]
        has_code = "close_code" in {r[1] for r in db.execute("pragma table_info(items)")}
        dec_open = [dict(r) for r in db.execute("select created from decisions where status='open'")]
    finally:
        db.close()
    created = [i for i in items if since <= i["created"] < until]
    closed = [i for i in items if i["closed"] and since <= i["closed"] < until]
    codes = {}
    for i in closed:
        c = (i.get("close_code") if has_code else "") or "(none)"
        codes[c] = codes.get(c, 0) + 1
    false_alarm = codes.get("not_a_bug", 0) + codes.get("duplicate", 0)
    coded = sum(n for c, n in codes.items() if c != "(none)")
    reopened = sum(1 for e in ev if e["op"] == "add" and json.loads(e["data"] or "{}").get("reopened")) + \
        sum(1 for e in ev if e["op"] == "status" and json.loads(e["data"] or "{}").get("to") == "reopened")
    # lead time: item created -> first time it reached `verified` (inside the window)
    first_verified = {}
    for e in all_status:
        d = json.loads(e["data"] or "{}")
        if d.get("to") == "verified" and e["item_id"] not in first_verified:
            first_verified[e["item_id"]] = e["at"]
    by_id = {i["id"]: i for i in items}
    lead_h = [(at - by_id[iid]["created"]) / 3600 for iid, at in first_verified.items()
              if iid in by_id and since <= at < until]
    human_ev = [e for e in ev if str(e["by"]).startswith("human:")]
    touched = {e["item_id"] for e in ev if e["item_id"]}
    human_items = {e["item_id"] for e in human_ev if e["item_id"]}
    ended = [i for i in closed] + [by_id[x] for x in first_verified if x in by_id and since <= first_verified[x] < until]
    ended_ids = {i["id"] for i in ended}
    return {
        "measured": True,
        "items_created": len(created), "items_closed": len(closed), "close_codes": codes,
        "false_alarm_rate": _rate(false_alarm, coded), "closed_with_code": coded,
        "reopens": reopened, "reopen_rate": _rate(reopened, len(closed) + reopened),
        "verified": len(lead_h), "lead_time_h_median": _median(lead_h),
        "human_events": len(human_ev), "items_touched": len(touched),
        "human_touch_per_item": _rate(len(human_ev), len(touched)),
        "auto_share": _rate(len(ended_ids - human_items), len(ended_ids)),
        "open_items": sum(1 for i in items if i["status"] in L.OPEN),
        "needs_human": sum(1 for i in items if i["status"] == "needs_human"),
        "decisions_open": len(dec_open),
        "decision_age_h_median": _median([(until - d["created"]) / 3600 for d in dec_open]),
    }


def store_metrics(since: float, until: float, path: str = "") -> dict:
    db = _ro(path or store_path())
    if db is None:
        return {"measured": False}
    try:
        cols = {r[1] for r in db.execute("pragma table_info(usage)")}
        tasks = [dict(r) for r in db.execute("select kind, status from tasks where created>=? and created<?",
                                             (since, until))]
        evk = {r["kind"]: r["n"] for r in db.execute(
            "select kind, count(*) n from events where ts>=? and ts<? group by kind", (since, until))}
        extra = ", sum(tokens_cache) tc, sum(cost_usd) cost" if {"tokens_cache", "cost_usd"} <= cols else ""
        runs = [dict(r) for r in db.execute(
            "select model, count(*) n, sum(seconds) s, sum(case when tokens_in is not null then 1 else 0 end) m,"
            f" sum(tokens_in) ti, sum(tokens_out) tout{extra} from usage where backend='agent_runner'"
            " and ts>=? and ts<? group by model", (since, until))]
    finally:
        db.close()
    by_kind = {}
    for t in tasks:
        k = by_kind.setdefault(t["kind"], {})
        k[t["status"]] = k.get(t["status"], 0) + 1
    n = sum(r["n"] for r in runs)
    measured = sum(r["m"] or 0 for r in runs)
    cost = sum(r.get("cost") or 0 for r in runs) if extra else None
    done = sum(v.get("done", 0) for v in by_kind.values())
    return {
        "measured": True,
        "tasks": len(tasks), "tasks_by_kind": by_kind,
        "tasks_failed": sum(v.get("failed", 0) for v in by_kind.values()),
        "blocked_events": evk.get("blocked", 0), "failed_attempts": evk.get("failed_attempt", 0),
        "agent_runs": n, "agent_hours": round(sum(r["s"] or 0 for r in runs) / 3600, 2),
        "token_measured_share": _rate(measured, n),
        "tokens_in": sum(r["ti"] or 0 for r in runs), "tokens_out": sum(r["tout"] or 0 for r in runs),
        "tokens_cache": sum(r.get("tc") or 0 for r in runs) if extra else None,
        "cost_usd": round(cost, 4) if cost is not None and measured else None,
        "cost_per_done_task": round(cost / done, 4) if cost and measured and done else None,
        "runs_by_model": {r["model"]: {"runs": r["n"], "hours": round((r["s"] or 0) / 3600, 2),
                                       "cost_usd": round(r["cost"], 4) if r.get("cost") else None} for r in runs},
    }


def _ts(s: str) -> float:
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def daemon_metrics(since: float, until: float, path: str = "") -> dict:
    p = path or health_path()
    if not os.path.isfile(p):
        return {"measured": False}
    by = {}
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if not since <= _ts(j.get("ts")) < until:
                continue
            d = by.setdefault(j.get("label") or j.get("name") or "?", {})
            d[j.get("event") or "?"] = d.get(j.get("event") or "?", 0) + 1
    tot = lambda ev: sum(d.get(ev, 0) for d in by.values())  # noqa: E731
    return {"measured": True, "fatal": tot("fatal"), "transient": tot("transient"),
            "restarted": tot("restarted") + tot("started"), "by_daemon": by}


def feedback_metrics(since: float, until: float, folder: str = "") -> dict:
    d = folder or os.path.join(paths.work_dir(), "feedback")
    files = glob.glob(os.path.join(d, "*.jsonl"))
    if not files:
        return {"measured": True, "records": 0, "by_action": {}}
    acts = {}
    n = 0
    for fp in files:
        with open(fp, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if since <= _ts(j.get("ts")) < until:
                    n += 1
                    a = j.get("human_action") or "?"
                    acts[a] = acts.get(a, 0) + 1
    return {"measured": True, "records": n, "by_action": acts}


# ----------------------------------------------------------------------------- snapshot + rules

def shadow_path() -> str:
    return os.path.join(paths.work_dir(), "metrics", "toolkit", "shadow.jsonl")


def record_shadow_outcome(row: dict, path: str = "") -> None:
    """One line per steward MR a HUMAN decided (merged / closed): what §6 shadow said at that head vs what the
    human did. S3 (auto-merge develop) is allowed only after 2 weeks where these agree (§6 'bật hai giai đoạn')."""
    p = path or shadow_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({**row, "at": row.get("at") or time.time()}, ensure_ascii=False) + "\n")


def shadow_metrics(since: float, until: float, path: str = "") -> dict:
    """agree = shadow 'would merge' and the human merged, or shadow 'no' and the human closed / did not merge
    as-is. too_strict = human merged what shadow refused (the reasons tell which rule); too_loose = shadow would
    merge but the human closed it — the dangerous kind."""
    rows = []
    try:
        with open(path or shadow_path(), encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if since <= float(r.get("at") or 0) < until:
                    rows.append(r)
    except OSError:
        return {"measured": False}
    if not rows:
        return {"measured": False}
    agree = sum(1 for r in rows if bool(r.get("would_merge")) == (r.get("human") == "merged"))
    strict = [r for r in rows if not r.get("would_merge") and r.get("human") == "merged"]
    loose = [r for r in rows if r.get("would_merge") and r.get("human") != "merged"]
    why = {}
    for r in strict:
        for x in r.get("reasons") or []:
            key = x.split(" (§")[-1].rstrip(")") if "(§" in x else x[:40]
            why[key] = why.get(key, 0) + 1
    return {"measured": True, "decided": len(rows), "agree": agree, "agree_rate": round(agree / len(rows), 3),
            "too_strict": len(strict), "too_loose": len(loose), "strict_by_rule": why}


def compute(days: float = 7, until: float = None, sources: dict = None) -> dict:
    until = float(until or time.time())
    since = until - days * DAY
    s = sources or {}
    return {
        "window": {"since": since, "until": until, "days": days,
                   "label": dt.datetime.fromtimestamp(until).strftime("%G-W%V")},
        "ledger": ledger_metrics(since, until, s.get("ledger", "")),
        "store": store_metrics(since, until, s.get("store", "")),
        "daemons": daemon_metrics(since, until, s.get("daemons", "")),
        "feedback": feedback_metrics(since, until, s.get("feedback", "")),
        "shadow": shadow_metrics(since, until, s.get("shadow", "")),
        "unmeasured": ["debate rounds (temp/codex/* — kết quả chưa ghi vào store)",
                       "review finding accepted / rejected (review.json — chưa gộp)"],
    }


def _g(m, *keys):
    for k in keys:
        m = (m or {}).get(k)
    return m


RULES = {
    "false_alarms": ("Toolkit: báo nhầm cao — luật phát hiện cần siết",
                     lambda m, p: f"{_g(m,'ledger','false_alarm_rate'):.0%} việc đóng là not_a_bug/duplicate "
                     f"({_g(m,'ledger','closed_with_code')} việc có mã)"
                     if (_g(m, "ledger", "closed_with_code") or 0) >= MIN_SAMPLE
                     and (_g(m, "ledger", "false_alarm_rate") or 0) > 0.30 else None),
    "reopens": ("Toolkit: tỷ lệ mở lại cao — bản sửa chưa đúng gốc",
                lambda m, p: f"mở lại {_g(m,'ledger','reopen_rate'):.0%} ({_g(m,'ledger','reopens')} lần)"
                if (_g(m, "ledger", "items_closed") or 0) + (_g(m, "ledger", "reopens") or 0) >= MIN_SAMPLE
                and (_g(m, "ledger", "reopen_rate") or 0) > 0.15 else None),
    "cost_up": ("Toolkit: chi phí mỗi task tăng mạnh so tuần trước",
                lambda m, p: (f"{_g(m,'store','cost_per_done_task')} USD/task so với {_g(p,'store','cost_per_done_task')}"
                              if _g(m, "store", "cost_per_done_task") and _g(p, "store", "cost_per_done_task")
                              and _g(m, "store", "cost_per_done_task") > 1.5 * _g(p, "store", "cost_per_done_task")
                              else None)),
    "tokens_unmeasured": ("Toolkit: lượt agent không ghi token — không đo được chi phí",
                          lambda m, p: f"chỉ {_g(m,'store','token_measured_share'):.0%} của "
                          f"{_g(m,'store','agent_runs')} lượt có token"
                          if (_g(m, "store", "agent_runs") or 0) >= MIN_SAMPLE
                          and (_g(m, "store", "token_measured_share") or 0) < 0.9 else None),
    "daemon_fatal": ("Toolkit: daemon chết hẳn (fatal) trong tuần",
                     lambda m, p: f"{_g(m,'daemons','fatal')} lần fatal: " + ", ".join(
                         f"{k}={v.get('fatal')}" for k, v in (_g(m, "daemons", "by_daemon") or {}).items() if v.get("fatal"))
                     if (_g(m, "daemons", "fatal") or 0) > 0 else None),
    "feedback_unused": ("Toolkit: can thiệp của người không được ghi vào feedback (vòng học không chạy)",
                        lambda m, p: f"{_g(m,'ledger','human_events')} thao tác người trong sổ, "
                        f"{_g(m,'feedback','records')} bản ghi feedback"
                        if (_g(m, "ledger", "human_events") or 0) >= MIN_SAMPLE
                        and (_g(m, "feedback", "records") or 0) == 0 else None),
    "shadow_too_loose": ("Steward: luật merge §6 (shadow) lẽ ra merge MR mà bạn đã đóng — chưa được bật S3",
                         lambda m, p: f"{_g(m,'shadow','too_loose')}/{_g(m,'shadow','decided')} MR"
                         if (_g(m, "shadow", "too_loose") or 0) > 0 else None),
    "decisions_waiting": ("Toolkit: quyết định chờ người quá lâu",
                          lambda m, p: f"{_g(m,'ledger','decisions_open')} quyết định mở, trung vị "
                          f"{_g(m,'ledger','decision_age_h_median')} giờ"
                          if (_g(m, "ledger", "decision_age_h_median") or 0) > 72 else None),
}


def check(m: dict, prev: dict = None) -> list:
    out = []
    for rule, (title, fn) in RULES.items():
        try:
            ev = fn(m, prev or {})
        except (TypeError, ValueError, ZeroDivisionError):
            ev = None
        if ev:
            out.append({"rule": rule, "title": title, "evidence": ev})
    return out


def previous(label: str, folder: str = "") -> dict:
    d = folder or snapshot_dir()
    older = sorted(f for f in glob.glob(os.path.join(d, "*.json")) if os.path.basename(f) < f"{label}.json")
    if not older:
        return {}
    with open(older[-1], encoding="utf-8") as f:
        return json.load(f)


def latest(folder: str = "") -> dict:
    files = sorted(glob.glob(os.path.join(folder or snapshot_dir(), "*.json")))
    if not files:
        return {}
    with open(files[-1], encoding="utf-8") as f:
        return json.load(f)


def write_snapshot(m: dict, folder: str = "") -> str:
    d = folder or snapshot_dir()
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{m['window']['label']}.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p


def raise_alerts(alerts: list, label: str, path: str = "") -> list:
    """Each alert -> a `toolkit` item, deduped by rule (fingerprint metric:<rule>): the same rule firing
    again raises seen_count / reopens a closed one, it never piles up duplicates."""
    out = []
    for a in alerts:
        op = L.new_op("add", "agent:toolkit_metrics", project="toolkit", kind="issue", severity="S3",
                      title=a["title"], fingerprint=f"metric:{a['rule']}", source="toolkit_metrics",
                      evidence=f"{label}: {a['evidence']}")
        out.append({"rule": a["rule"], **L.submit(op, path)})
    return out
