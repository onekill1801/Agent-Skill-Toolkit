"""etask capacity series (work/metrics/etask-capacity/<date>.jsonl, written by etask_capacity.py run):
window aggregation, before/after comparison by deploy, and SLO checks. Pure functions over the files —
no network, stdlib only.

Row shape (one per run): taken_at, api{from,to,requests,time_sum_s,5xx,p95,bands,routes{"M /path":{n,t,e5,mx,b}}},
db{<host>:{counters...}}, tablet{FoundRowsPool*, Transactions{TotalTime ns}}, reflag{max_s,...},
outbox{by_status{PENDING{n,oldest_s}}}, kafka{topic:{group:{lag}}}, pods{image,cpu_m_total}.
Counters (db, tablet) are cumulative: rates come from consecutive pairs.

SLO (PLAN etask ×100): route THƯỜNG p95 < 200 ms, route NẶNG p95 < 1 s. Per-route data only has latency
bands, so "p95 < X" is decided EXACTLY as "share of requests under X >= 95 %" (X ∈ {200 ms, 1 s} = band edges).
"""

import datetime as dt
import glob
import json
import os
import re
import statistics

VN = dt.timezone(dt.timedelta(hours=7))
# Heavy (p95 < 1 s) routes: dashboards and big searches. The explicit list is still waiting for the user's
# call (scale-1m U7); everything else is THƯỜNG (p95 < 200 ms).
HEAVY_PATTERNS = [r"/my-dashboard/", r"/dashboard", r"/org/", r"^\S+ /search-project$", r"/report",
                  r"/export", r"/statistic", r"/view-grants/.*/list-tasks"]
SLO_NORMAL_S, SLO_HEAVY_S, SLO_SHARE = 0.2, 1.0, 0.95
SLO_MIN_REQ = 50            # a route needs this many requests in the hour to be judged
TX_CAP_DEFAULT = 80
MAX_PAIR_S = 2 * 3600
OVERLAP_TOL = dt.timedelta(minutes=2)
POD_SLACK = dt.timedelta(minutes=15)       # consecutive rows further apart than this give no rate (gap in the series)
_HEAVY_RE = [re.compile(p) for p in HEAVY_PATTERNS]


def ts(row) -> dt.datetime:
    return dt.datetime.fromisoformat(row["taken_at"])


def ok(sec) -> bool:
    return isinstance(sec, dict) and "error" not in sec


def load_rows(folder: str) -> list:
    out = []
    for f in sorted(glob.glob(os.path.join(folder, "*.jsonl"))):
        if os.path.basename(f) == "deploys.jsonl":
            continue
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    ts(r)
                except (ValueError, KeyError, TypeError):
                    continue
                out.append(r)
    out.sort(key=ts)
    return out


def is_heavy(route: str) -> bool:
    return any(p.search(route) for p in _HEAVY_RE)


def group_of(route: str) -> str:
    """'POST /v2/tasks/{id}' -> 'tasks'; 'GET /my-dashboard/org/x' -> 'my-dashboard'."""
    m = re.match(r"\S+ /(?:v\d+/)?([^/]+)", route)
    return m.group(1) if m else route


def _band_share(b: dict, n: int):
    """(share < 200 ms, share < 1 s) from latency bands."""
    if not n:
        return None, None
    lt02 = b.get("lt_0_2", 0)
    return lt02 / n, (lt02 + b.get("0_2_1", 0)) / n


def slo_ok(route: str, n: int, b: dict) -> bool:
    s02, s1 = _band_share(b, n)
    return (s1 if is_heavy(route) else s02) >= SLO_SHARE


# ------------------------------------------------------------------ deploys
def deploy_marks(rows: list, deploys: list = None) -> list:
    """[(time, image)] deploy EVENTS sorted by time: image entries of deploys.jsonl (12-minute granularity) plus
    image changes seen in the capacity rows (hourly); consecutive marks of the same image collapse to the
    earliest, so A -> B -> A (rollback) keeps three events."""
    ev = []
    for d in deploys or []:
        if d.get("image") and d.get("at"):
            try:
                ev.append((dt.datetime.fromisoformat(d["at"]), d["image"]))
            except ValueError:
                continue
    logged = list(ev)
    prev, prev_t = None, None
    for r in rows:
        img = (r.get("pods") or {}).get("image") if ok(r.get("pods")) else None
        if img and img != prev:
            # an hourly sighting only adds an event when deploys.jsonl has none for that image since the
            # previous sighting (otherwise a late sighting after a rollback would invent a new deploy)
            if prev is not None and not any(i == img and prev_t - POD_SLACK < t <= ts(r) for t, i in logged):
                ev.append((ts(r), img))
            prev = img
        if img:
            prev_t = ts(r)
    out = []
    for t, i in sorted(ev, key=lambda x: x[0]):
        if not out or out[-1][1] != i:
            out.append((t, i))
    return out


def deploy_windows(marks: list, image: str, days: float, now: dt.datetime):
    """The LATEST deploy of `image`: before = [max(previous deploy, t - days), t),
    after = [t, min(next deploy, t + days, now))."""
    idx = next((k for k in range(len(marks) - 1, -1, -1) if marks[k][1] == image), None)
    if idx is None:
        raise KeyError(f"không thấy bản deploy {image} trong deploys.jsonl / pods.image "
                       f"(có: {', '.join(i for _, i in marks) or 'trống'})")
    t = marks[idx][0]
    span = dt.timedelta(days=days)
    lo = max(marks[idx - 1][0], t - span) if idx > 0 else t - span
    hi = min([t + span, now] + ([marks[idx + 1][0]] if idx + 1 < len(marks) else []))
    return (lo, t), (t, hi)


# ------------------------------------------------------------------ window aggregation
def _hour_ok(r, hours, weekdays_only) -> bool:
    ref = ts(r) - dt.timedelta(minutes=30)        # the API section covers the 60 min before taken_at
    if weekdays_only and ref.weekday() >= 5:
        return False
    return hours is None or hours[0] <= ref.hour <= hours[1]


def select(rows, lo, hi, hours=None, weekdays_only=False) -> list:
    """Rows taken in [lo, hi] (closed: the sample taken exactly at hi covers the hour BEFORE it; aggregate()
    then keeps only API intervals fully inside the window)."""
    return [r for r in rows if lo <= ts(r) <= hi and _hour_ok(r, hours, weekdays_only)]


def _api_rows(rows, lo=None, hi=None):
    """API sections inside [lo, hi] (each covers the 60 min BEFORE taken_at: a sample straddling a deploy
    belongs to neither side), without counting the same traffic twice: a section overlapping the previous
    kept one by more than OVERLAP_TOL (a manual re-run) is dropped; scheduler jitter of a minute is kept."""
    out, last_to = [], None
    for r in rows:
        a = r.get("api")
        if not ok(a) or not isinstance(a.get("requests"), int):
            continue
        try:
            fr, to = dt.datetime.fromisoformat(a["from"]), dt.datetime.fromisoformat(a["to"])
        except (KeyError, ValueError):
            continue
        if (lo and fr < lo) or (hi and to > hi):
            continue
        if last_to and fr < last_to - OVERLAP_TOL:
            continue
        out.append(a)
        last_to = to
    return out


def _pairs(rows, sec=None):
    """Consecutive observations (of section `sec` when given: a partial run in between does not break them)."""
    if sec:
        rows = [r for r in rows if ok(r.get(sec))]
    for a, b in zip(rows, rows[1:]):
        d = (ts(b) - ts(a)).total_seconds()
        if 0 < d <= MAX_PAIR_S:
            yield a, b, d


def _med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _max(xs):
    xs = [x for x in xs if x is not None]
    return max(xs) if xs else None


def _route_stats(routes: dict) -> dict:
    n = sum(v["n"] for v in routes.values())
    b = {}
    for v in routes.values():
        for k, c in v["b"].items():
            b[k] = b.get(k, 0) + c
    s02, s1 = _band_share(b, n)
    t = sum(v["t"] for v in routes.values())
    return {"n": n, "lt200": s02, "lt1s": s1, "avg_ms": (t / n * 1000) if n else None}


def aggregate(rows: list, hosts: list = None, lo=None, hi=None) -> dict:
    """One window -> flat metrics. API counts are summed; counters -> rate over usable pairs (sum of deltas /
    sum of seconds); point-in-time gauges -> median and max over rows."""
    m = {"rows": len(rows)}
    apis = _api_rows(rows, lo, hi)
    routes = {}
    for a in apis:
        for k, v in (a.get("routes") or {}).items():
            c = routes.setdefault(k, {"n": 0, "t": 0.0, "e5": 0, "b": {}})
            c["n"] += v.get("n", 0)
            c["t"] += v.get("t", 0.0)
            c["e5"] += v.get("e5", 0)
            for bk, bv in (v.get("b") or {}).items():
                c["b"][bk] = c["b"].get(bk, 0) + bv
    req = sum(a.get("requests") or 0 for a in apis)
    bands = {}
    for a in apis:
        for k, c in (a.get("bands") or {}).items():
            bands[k] = bands.get(k, 0) + c
    s02, s1 = _band_share(bands, req)
    hrs = len(apis)
    m["api"] = {"hours": hrs, "req_s": req / (hrs * 3600) if hrs else None,
                "avg_ms": (sum(a.get("time_sum_s") or 0 for a in apis) / req * 1000) if req else None,
                "lt200": s02, "ge1s": (1 - s1) if s1 is not None else None,
                "p95_med_s": _med([a.get("p95") for a in apis]),
                "5xx": sum(a.get("5xx") or 0 for a in apis) if hrs else None}
    hourly_min = SLO_MIN_REQ * max(hrs, 1)
    judged = {k: v for k, v in routes.items() if v["n"] >= hourly_min}
    for cls, heavy in (("normal", False), ("heavy", True)):
        sel = {k: v for k, v in judged.items() if is_heavy(k) == heavy}
        st = _route_stats(sel)
        st["routes"] = len(sel)
        st["slo_ok"] = sum(1 for k, v in sel.items() if slo_ok(k, v["n"], v["b"]))
        m["api"][cls] = st
    groups = {}
    for k, v in routes.items():
        groups.setdefault(group_of(k), {})[k] = v
    m["groups"] = {g: {**_route_stats(rs), "t": sum(v["t"] for v in rs.values())} for g, rs in groups.items()}
    m["routes"] = {k: {**_route_stats({k: v}), "t": v["t"]} for k, v in routes.items()}

    # tablet etask_global: average concurrent transactions = busy seconds / wall seconds
    busy = waits = secs = 0.0
    for a, b, d in _pairs(rows, "tablet"):
        x = tx_busy(a, b)
        if x:
            busy, waits, secs = busy + x[0] * d, waits + x[2], secs + d
    tabs = [r["tablet"] for r in rows if ok(r.get("tablet"))]
    cap = _max([t.get("FoundRowsPoolCapacity") for t in tabs]) or TX_CAP_DEFAULT
    m["tx"] = {"busy_avg": busy / secs if secs else None, "cap": cap,
               "waits_h": waits / secs * 3600 if secs else None,
               "inuse_med": _med([t.get("FoundRowsPoolInUse") for t in tabs]),
               "inuse_max": _max([t.get("FoundRowsPoolInUse") for t in tabs])}

    # MySQL hosts
    hs = hosts or sorted({h for r in rows if ok(r.get("db")) for h in r["db"] if re.match(r"\d", h)})
    m["db"] = {}
    for h in hs:
        acc = {"read": 0, "write": 0, "lock": 0, "q": 0}
        secs = 0.0
        for a, b, d in _pairs(rows, "db"):
            x, y = (a.get("db") or {}).get(h), (b.get("db") or {}).get(h)
            if not (ok(a.get("db")) and ok(b.get("db")) and isinstance(x, dict) and isinstance(y, dict)):
                continue
            keys = ("Innodb_rows_read", "Innodb_rows_inserted", "Innodb_rows_updated", "Innodb_rows_deleted",
                    "Innodb_row_lock_waits", "Questions")
            try:
                raw = {k: y[k] - x[k] for k in keys}
                restarted = y.get("Uptime", 0) < x.get("Uptime", 0)
            except (KeyError, TypeError):
                continue
            if restarted or min(raw.values()) < 0:      # MySQL restarted: counters started again
                continue
            dl = {"read": raw["Innodb_rows_read"], "lock": raw["Innodb_row_lock_waits"], "q": raw["Questions"],
                  "write": raw["Innodb_rows_inserted"] + raw["Innodb_rows_updated"] + raw["Innodb_rows_deleted"]}
            for k in acc:
                acc[k] += dl[k]
            secs += d
        m["db"][h] = {k: (v / secs if secs else None) for k, v in acc.items()}

    rf = [r["reflag"] for r in rows if ok(r.get("reflag"))]
    m["reflag"] = {"max_med": _med([x.get("max_s") for x in rf]), "max_max": _max([x.get("max_s") for x in rf]),
                   "over60_max": _max([x.get("over_60s") for x in rf])}
    ob = [((r["outbox"].get("by_status") or {}).get("PENDING") or {}) for r in rows if ok(r.get("outbox"))]
    m["outbox"] = {"pending_med": _med([o.get("n", 0) for o in ob]), "pending_max": _max([o.get("n", 0) for o in ob]),
                   "oldest_med": _med([o.get("oldest_s", 0) for o in ob]),
                   "oldest_max": _max([o.get("oldest_s", 0) for o in ob])}
    lag = {}
    for r in rows:
        if not ok(r.get("kafka")):
            continue
        for topic, groups_ in r["kafka"].items():
            if not isinstance(groups_, dict) or "error" in groups_:
                continue
            for g, v in groups_.items():
                if isinstance(v, dict) and isinstance(v.get("lag"), (int, float)):
                    lag.setdefault(f"{topic}/{g}", []).append(v["lag"])
    m["kafka"] = {k: {"med": _med(v), "max": _max(v)} for k, v in lag.items()}
    pods = [r["pods"] for r in rows if ok(r.get("pods"))]
    m["pods"] = {"cpu_m_med": _med([p.get("cpu_m_total") for p in pods]),
                 "images": sorted({p.get("image") for p in pods if p.get("image")})}
    return m


# ------------------------------------------------------------------ compare (table)
def _fmt(v, kind):
    if v is None:
        return "-"
    if kind == "pct":
        return f"{v * 100:.1f}%"
    if kind == "ms":
        return f"{v:.0f}"
    if kind == "s":
        return f"{v:.2f}"
    if kind == "int":
        return f"{v:.0f}"
    return f"{v:.1f}"


def _delta(a, b, kind):
    if a is None or b is None:
        return ""
    if kind == "pct":
        return f"{(b - a) * 100:+.1f} điểm"
    if a == 0:
        return "" if b == 0 else "mới"
    return f"{(b - a) / a * 100:+.0f}%"


def compare_lines(before: dict, after: dict, top_groups: int = 12) -> list:
    """(metric, before, after, change) rows; lower is better everywhere except '<200 ms' and 'SLO đạt'."""
    out = []

    def add(name, a, b, kind):
        out.append((name, _fmt(a, kind), _fmt(b, kind), _delta(a, b, kind)))

    A, B = before["api"], after["api"]
    out.append(("số dòng / giờ API", f"{before['rows']} / {A['hours']}", f"{after['rows']} / {B['hours']}", ""))
    add("API req/s", A["req_s"], B["req_s"], "f")
    add("API TB ms", A["avg_ms"], B["avg_ms"], "ms")
    add("API p95 giờ (trung vị) s", A["p95_med_s"], B["p95_med_s"], "s")
    add("API <200 ms", A["lt200"], B["lt200"], "pct")
    add("API >=1 s", A["ge1s"], B["ge1s"], "pct")
    add("API 5xx", A["5xx"], B["5xx"], "int")
    for cls, label, key in (("normal", "THƯỜNG", "lt200"), ("heavy", "NẶNG", "lt1s")):
        a, b = A[cls], B[cls]
        out.append((f"route {label} đạt SLO", f"{a['slo_ok']}/{a['routes']}", f"{b['slo_ok']}/{b['routes']}", ""))
        add(f"route {label} {'<200 ms' if key == 'lt200' else '<1 s'}", a[key], b[key], "pct")
        add(f"route {label} TB ms", a["avg_ms"], b["avg_ms"], "ms")
    groups = sorted(set(before["groups"]) | set(after["groups"]),
                    key=lambda g: -max(before["groups"].get(g, {}).get("t", 0), after["groups"].get(g, {}).get("t", 0)))
    for g in groups[:top_groups]:
        a, b = before["groups"].get(g, {}), after["groups"].get(g, {})
        add(f"  nhóm {g} <200 ms", a.get("lt200"), b.get("lt200"), "pct")
        add(f"  nhóm {g} TB ms", a.get("avg_ms"), b.get("avg_ms"), "ms")
    tA, tB = before["tx"], after["tx"]
    add(f"slot tx etask_global TB (trần {tB['cap'] or tA['cap']})", tA["busy_avg"], tB["busy_avg"], "f")
    add("slot tx InUse max", tA["inuse_max"], tB["inuse_max"], "int")
    add("FoundRowsPool chờ /giờ", tA["waits_h"], tB["waits_h"], "f")
    for h in sorted(set(before["db"]) | set(after["db"])):
        a, b = before["db"].get(h, {}), after["db"].get(h, {})
        short = "." + h.rsplit(".", 1)[-1]
        add(f"DB {short} đọc dòng/s", a.get("read"), b.get("read"), "int")
        add(f"DB {short} ghi dòng/s", a.get("write"), b.get("write"), "f")
        add(f"DB {short} khoá chờ/s", a.get("lock"), b.get("lock"), "f")
        add(f"DB {short} query/s", a.get("q"), b.get("q"), "int")
    add("reference lag max s (trung vị)", before["reflag"]["max_med"], after["reflag"]["max_med"], "int")
    add("reference lag max s (max)", before["reflag"]["max_max"], after["reflag"]["max_max"], "int")
    add("outbox PENDING (trung vị)", before["outbox"]["pending_med"], after["outbox"]["pending_med"], "int")
    add("outbox tuổi cũ nhất s (max)", before["outbox"]["oldest_max"], after["outbox"]["oldest_max"], "int")
    for k in sorted(set(before["kafka"]) | set(after["kafka"])):
        a, b = before["kafka"].get(k, {}), after["kafka"].get(k, {})
        add(f"lag {k} (max)", a.get("max"), b.get("max"), "int")
    add("CPU app m (trung vị)", before["pods"]["cpu_m_med"], after["pods"]["cpu_m_med"], "int")
    out.append(("image", ",".join(before["pods"]["images"]) or "-", ",".join(after["pods"]["images"]) or "-", ""))
    return out


def render(lines: list, head=("chỉ số", "trước", "sau", "đổi")) -> str:
    rows = [head] + lines
    w = [max(len(str(r[i])) for r in rows) for i in range(4)]
    return "\n".join(f"{r[0]:<{w[0]}}  {r[1]:>{w[1]}}  {r[2]:>{w[2]}}  {r[3]}" for r in rows)


# ------------------------------------------------------------------ SLO checks (used by prod_detect)
def slo_api(api: dict) -> dict:
    """One hour's API section -> {class: [(route, n, share_under, excess)]} of routes that miss the SLO.
    excess = requests over the SLO edge beyond the allowed 5 % (ranks busy offenders first)."""
    out = {"normal": [], "heavy": []}
    for k, v in (api.get("routes") or {}).items():
        n = v.get("n", 0)
        if n < SLO_MIN_REQ or slo_ok(k, n, v.get("b") or {}):
            continue
        s02, s1 = _band_share(v.get("b") or {}, n)
        heavy = is_heavy(k)
        share = s1 if heavy else s02
        out["heavy" if heavy else "normal"].append((k, n, share, (SLO_SHARE - share) * n))
    for v in out.values():
        v.sort(key=lambda x: -x[3])
    return out


def judged_routes(api: dict, heavy: bool) -> int:
    return sum(1 for k, v in (api.get("routes") or {}).items()
               if v.get("n", 0) >= SLO_MIN_REQ and is_heavy(k) == heavy)


def tx_busy(a: dict, b: dict):
    """(avg concurrent tx, capacity, pool waits) between two rows, or None."""
    ta, tb = a.get("tablet"), b.get("tablet")
    d = (ts(b) - ts(a)).total_seconds()
    if not (ok(ta) and ok(tb)) or not 0 < d <= MAX_PAIR_S:
        return None
    try:
        busy = (tb["Transactions"]["TotalTime"] - ta["Transactions"]["TotalTime"]) / 1e9 / d
        waits = tb["FoundRowsPoolWaitCount"] - ta["FoundRowsPoolWaitCount"]
    except (KeyError, TypeError):
        return None
    if busy < 0 or waits < 0:
        return None
    return busy, tb.get("FoundRowsPoolCapacity") or TX_CAP_DEFAULT, waits
