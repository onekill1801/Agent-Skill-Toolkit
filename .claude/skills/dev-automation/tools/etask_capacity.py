#!/usr/bin/env python3
"""Số đo NĂNG LỰC etask prod mỗi giờ (chỉ đọc) -> work/metrics/etask-capacity/<ngày>.jsonl.

Thu một dòng/lần chạy gồm:
  api      ingress mọi route /services/etask/api/* trong 60 phút trước (Kibana logs-ingress-prod, upstream gateway prod)
  db       global_status cộng dồn của 3 host MySQL (.240 / .153 / .45) + table_io_waits các bảng danh bạ/reference trên etask_global
  tablet   vttablet etask_global /debug/vars: FoundRowsPool (pool transaction thật), histogram transaction, Kills, Errors
  reflag   trễ 60 stream Materialize sync_reference_tables
  outbox   PENDING + bản tin cũ nhất
  kafka    lag các consumer group etask
  pods     image, số pod, CPU/RAM (kubectl top)

Số cộng dồn (db, tablet) để nguyên; `report` lấy hiệu hai dòng để ra tốc độ.

  python agentkit.py etask_capacity run              # thu 1 dòng
  python agentkit.py etask_capacity report [--date D] # tóm tắt theo giờ
  python agentkit.py etask_capacity compare --deploy 0.293.45 [--days 3] [--hours 8-17|--all-hours] [--json]
  python agentkit.py etask_capacity compare --before D1:D2 --after D3:D4 [...]   # so trước/sau (chỉ đọc file)
  python agentkit.py etask_capacity install-timer     # systemd user: phút 17 mỗi giờ
Kế hoạch: temp/etask-100x/PLAN.md (G0-M1).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import prod_snapshot as ps  # noqa: E402  (Kibana helper dùng chung)
import runpy  # noqa: E402

runpy.run_path(os.path.join(HERE, "..", "..", "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.workflows.steward import capacity as C  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
OUT = os.path.join(ROOT, "work", "metrics", "etask-capacity")
TZ = dt.timezone(dt.timedelta(hours=7))

VT = ["kubectl", "--kubeconfig", os.path.join(ROOT, "work/kube/fke-kyta2-etask-migration.yaml"),
      "--context", "etask-migration-dev", "-n", "vitess-etask-prod"]
APP = ["kubectl", "--kubeconfig", os.path.join(ROOT, "work/kube/fke-kyta2-view-cluster-2.yaml"), "-n", "fpt-kyta-2"]
GLOBAL_TABLET = "zone1-0463201452"
STATUS_VARS = ["Uptime", "Threads_connected", "Threads_running", "Max_used_connections", "Questions",
               "Innodb_rows_read", "Innodb_rows_inserted", "Innodb_rows_updated", "Innodb_rows_deleted",
               "Innodb_buffer_pool_reads", "Innodb_buffer_pool_read_requests", "Innodb_row_lock_waits",
               "Innodb_row_lock_time", "Slow_queries", "Bytes_sent", "Bytes_received", "Com_commit"]
IO_TABLES = ["jhi_user", "user_info", "user_role_organization", "user_sub_organization", "organization",
             "project", "project_member", "list_task", "group_task", "project_list_task", "outbox_event",
             "integration_intake_trace", "approver_rule", "task_code_seq", "shedlock"]
KAFKA_TOPICS = ["etask-topic-task-init-request", "etask-task-completed", "etask-task-score-result",
                "working-calendar-event", "receivedRawDataEvent"]
ID_RE = re.compile(r'/(?=[^/]*\d)[A-Za-z0-9_\-.]{6,}(?=/|$)')


def _run(cmd, timeout=180, stdin=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return r.stdout


_VTCTLD = None


def _vtctld():
    global _VTCTLD
    if not _VTCTLD:
        _VTCTLD = _run(VT + ["get", "pods", "-l", "planetscale.com/component=vtctld",
                             "-o", "jsonpath={.items[0].metadata.name}"]).strip()
    return _VTCTLD


def _vtctl(*args, timeout=180):
    return _run(VT + ["exec", _vtctld(), "--", "/vt/bin/vtctldclient", "--server", "localhost:15999", *args],
                timeout=timeout)


def _sql(tablet, sql):
    """Chỉ dùng câu SELECT. ExecuteFetchAsDBA trả JSON {rows:[[...]]}."""
    if not re.match(r"(?is)\s*(select|show)\b", sql):
        raise ValueError("chỉ đọc")
    return json.loads(_vtctl("ExecuteFetchAsDBA", "--json", tablet, sql))["rows"]


def _section(fn):
    t0 = time.time()
    try:
        v = fn()
    except Exception as e:  # mỗi phần độc lập: hỏng một phần không mất cả dòng
        v = {"error": str(e)[:300]}
    if isinstance(v, dict):
        v["_ms"] = int((time.time() - t0) * 1000)
    return v


# ---------------------------------------------------------------- api
def api(end=None):
    end = end or dt.datetime.now(TZ).replace(second=0, microsecond=0)
    start = end - dt.timedelta(minutes=60)
    p = ps.PROFILES["etask-stats"]
    bands = {"range": {"field": "nginx.request_time", "keyed": True, "ranges": [
        {"key": "lt_0_2", "to": 0.2}, {"key": "0_2_1", "from": 0.2, "to": 1},
        {"key": "1_3", "from": 1, "to": 3}, {"key": "ge_3", "from": 3}]}}
    e5 = {"filter": {"range": {"http.response.status_code": {"gte": 500}}}}
    body = {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [
        ps._rng(start, end), {"wildcard": {"url.path": "*/services/etask/api/*"}},
        {"wildcard": {"nginx.upstream.name": "fpt-kyta-kyta-etask-gateway*"}}]}},
        "aggs": {"sum": {"sum": {"field": "nginx.request_time"}}, "bands": bands, "e5": e5,
                 "pct": {"percentiles": {"field": "nginx.request_time", "percents": [50, 95, 99]}},
                 "m": {"terms": {"field": "http.request.method", "size": 10}, "aggs": {
                     "paths": {"terms": {"field": "url.path", "size": 5000}, "aggs": {
                         "sum": {"sum": {"field": "nginx.request_time"}}, "bands": bands, "e5": e5,
                         "mx": {"max": {"field": "nginx.request_time"}}}}}}}}
    d = ps._kibana(p, p["ingress_index"], body, timeout=300)
    if "error" in d:
        raise RuntimeError(str(d["error"])[:300])
    a = d["aggregations"]
    n = d["hits"]["total"]["value"]
    routes = {}
    for m in a["m"]["buckets"]:
        for b in m["paths"]["buckets"]:
            k = m["key"] + " " + ID_RE.sub("/{id}", re.sub(r"^/etask", "", b["key"])).replace("/services/etask/api", "")
            c = routes.setdefault(k, {"n": 0, "t": 0.0, "e5": 0, "mx": 0.0, "b": {}})
            c["n"] += b["doc_count"]
            c["t"] = round(c["t"] + (b["sum"]["value"] or 0), 3)
            c["e5"] += b["e5"]["doc_count"]
            c["mx"] = max(c["mx"], b["mx"]["value"] or 0)
            for bk, bv in b["bands"]["buckets"].items():
                c["b"][bk] = c["b"].get(bk, 0) + bv["doc_count"]
    # top 300 by time + every route busy enough to be judged against the SLO (prod_detect slo_api)
    top = dict(sorted(routes.items(), key=lambda kv: -kv[1]["t"])[:300])
    top.update({k: v for k, v in routes.items() if v["n"] >= C.SLO_MIN_REQ})
    pv = a["pct"]["values"]
    return {"from": start.isoformat(), "to": end.isoformat(), "requests": n,
            "time_sum_s": round(a["sum"]["value"] or 0, 1), "5xx": a["e5"]["doc_count"],
            "p50": pv.get("50.0"), "p95": pv.get("95.0"), "p99": pv.get("99.0"),
            "bands": {k: v["doc_count"] for k, v in a["bands"]["buckets"].items()},
            "routes_total": len(routes), "covered": sum(c["n"] for c in routes.values()), "routes": top}


# ---------------------------------------------------------------- db
def _primaries():
    """tablet primary đầu tiên trên mỗi host MySQL của keyspace-etask + etask_global."""
    hosts = {}
    for line in _vtctl("GetTablets").splitlines():
        f = line.split()
        if len(f) >= 6 and f[3] == "primary" and f[1] in ("keyspace-etask", "etask_global"):
            hosts.setdefault(f[5].split(":")[0], f[0])
    return hosts


def db():
    names = ",".join(f"'{v}'" for v in STATUS_VARS)
    out = {}
    for host, tablet in sorted(_primaries().items()):
        rows = _sql(tablet, f"select variable_name, variable_value from performance_schema.global_status "
                            f"where variable_name in ({names})")
        out[host] = {"tablet": tablet, **{r[0]: int(float(r[1])) for r in rows}}
    tbl = ",".join(f"'{t}'" for t in IO_TABLES)
    rows = _sql(GLOBAL_TABLET, "select object_name, count_read, count_write from "
                               "performance_schema.table_io_waits_summary_by_table where object_schema='etask_global' "
                               f"and object_name in ({tbl})")
    out["global_io"] = {r[0]: [int(r[1]), int(r[2])] for r in rows}
    return out


# ---------------------------------------------------------------- tablet
def tablet():
    pod = next(l.split()[0] for l in _run(VT + ["get", "pods", "--no-headers"]).splitlines()
               if GLOBAL_TABLET.replace("zone1-", "vttablet-zone1-") in l)
    d = json.loads(_run(VT + ["get", "--raw", f"/api/v1/namespaces/vitess-etask-prod/pods/{pod}:15000/proxy/debug/vars"]))
    keep = {k: d[k] for k in d if re.match(r"(FoundRowsPool|TransactionPool|ConnPool)(Active|InUse|Capacity|WaitCount|WaitTime|Get)$", k)}
    tx = d.get("Transactions", {})
    keep["Transactions"] = {"TotalCount": tx.get("TotalCount"), "TotalTime": tx.get("TotalTime"),
                            "commit": tx.get("Histograms", {}).get("commit"),
                            "rollback": tx.get("Histograms", {}).get("rollback")}
    keep["Kills"] = d.get("Kills")
    keep["Errors"] = d.get("Errors")
    return keep


# ---------------------------------------------------------------- reflag
def reflag():
    w = json.loads(_vtctl("Workflow", "--keyspace", "keyspace-etask", "show", "--workflow", "sync_reference_tables"))
    now = time.time()
    lags = []
    for sh, st in w["workflows"][0]["shard_streams"].items():
        for s in st["streams"]:
            tx = int(s.get("transaction_timestamp", {}).get("seconds", 0) or 0)
            lags.append((round(now - tx) if tx else None, sh.split("/")[0], s.get("state")))
    vals = sorted(x[0] for x in lags if x[0] is not None)
    return {"streams": len(lags), "not_running": sum(1 for x in lags if x[2] != "Running"),
            "max_s": vals[-1] if vals else None, "median_s": vals[len(vals) // 2] if vals else None,
            "over_60s": sum(1 for v in vals if v > 60), "over_300s": sum(1 for v in vals if v > 300),
            "worst": [[x[1], x[0]] for x in sorted(lags, key=lambda x: -(x[0] or 0))[:5]]}


# ---------------------------------------------------------------- outbox
def outbox():
    rows = _sql(GLOBAL_TABLET, "select status, count(*), timestampdiff(second, min(created_at), utc_timestamp(3)) "
                               "from etask_global.outbox_event force index (idx_outbox_status_next_attempt) "
                               "where status in ('PENDING','FAILED') group by status")
    size = _sql(GLOBAL_TABLET, "select round(data_length/1e9,2), table_rows from information_schema.tables "
                               "where table_schema='etask_global' and table_name='outbox_event'")
    return {"by_status": {r[0]: {"n": int(r[1]), "oldest_s": int(r[2] or 0)} for r in rows},
            "data_gb": float(size[0][0]) if size else None, "rows_est": int(size[0][1]) if size else None}


# ---------------------------------------------------------------- kafka
def kafka():
    out = {}
    for t in KAFKA_TOPICS:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "agentkit.py"), "kafka_ui", "lag", "--project", "etask",
                            "--env", "prod", "--cluster", "p-kafka-kyta", "--topic", t],
                           capture_output=True, text=True, timeout=120, cwd=ROOT)
        try:
            d = json.loads(r.stdout)
            out[t] = {g.get("group"): {"lag": g.get("total_lag"), "members": g.get("members"), "state": g.get("state")}
                      for g in d.get("groups") or []}
        except Exception as e:
            out[t] = {"error": (r.stderr or str(e))[-200:]}
    return out


# ---------------------------------------------------------------- pods
def pods():
    img = _run(APP + ["get", "deploy", "kyta-etask", "-o",
                      "jsonpath={.spec.template.spec.containers[0].image}|{.status.replicas}|{.status.readyReplicas}"]).split("|")
    top = {}
    for line in _run(APP + ["top", "pods", "--no-headers"]).splitlines():
        f = line.split()
        if f and f[0].startswith("kyta-etask-") and not f[0].startswith("kyta-etask-gateway"):
            top[f[0][-5:]] = {"cpu_m": int(f[1].rstrip("m")), "mem_mi": int(f[2].rstrip("Mi"))}
    restarts = {}
    for line in _run(APP + ["get", "pods", "--no-headers"]).splitlines():
        f = line.split()
        if f and f[0].startswith("kyta-etask-") and not f[0].startswith("kyta-etask-gateway"):
            restarts[f[0][-5:]] = int(f[3]) if f[3].isdigit() else f[3]
    return {"image": img[0].split(":")[-1], "replicas": img[1], "ready": img[2], "top": top, "restarts": restarts,
            "cpu_m_total": sum(v["cpu_m"] for v in top.values())}


SECTIONS = {"api": api, "db": db, "tablet": tablet, "reflag": reflag, "outbox": outbox, "kafka": kafka, "pods": pods}


def run(only=None):
    now = dt.datetime.now(TZ)
    row = {"taken_at": now.isoformat(timespec="seconds")}
    for k, fn in SECTIONS.items():
        if not only or k in only:
            row[k] = _section(fn)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{now:%Y-%m-%d}.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    errs = {k: v["error"] for k, v in row.items() if isinstance(v, dict) and "error" in v}
    print(json.dumps({"ok": not errs, "file": os.path.join(OUT, f"{now:%Y-%m-%d}.jsonl"), "errors": errs},
                     ensure_ascii=False))
    return 0 if not errs else 2


def _rows(dates):
    out = []
    for d in dates:
        fp = os.path.join(OUT, f"{d}.jsonl")
        if os.path.exists(fp):
            out += [json.loads(l) for l in open(fp, encoding="utf-8") if l.strip()]
    return out


def report(date):
    prev_day = (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()
    rows = _rows([prev_day, date])
    hdr = ("giờ   req/s  TB ms  <200%  ≥1s%  5xx | .240 đọc k/s  khoá/s | slot tx TB  chờ | ref max s  >60s "
           "| outbox PEND  cũ s | task-init lag | CPU app")
    print(hdr)
    for a, b in zip(rows, rows[1:]):
        if not b["taken_at"].startswith(date):
            continue
        dtt = (dt.datetime.fromisoformat(b["taken_at"]) - dt.datetime.fromisoformat(a["taken_at"])).total_seconds() or 1
        ap = b.get("api", {})
        n = ap.get("requests") or 0
        bd = ap.get("bands", {})
        s = []
        s.append(f"{b['taken_at'][11:16]}  {n / 3600:5.1f}  {(ap.get('time_sum_s', 0) / n * 1000) if n else 0:5.0f}  "
                 f"{bd.get('lt_0_2', 0) / n * 100 if n else 0:5.1f}  {(bd.get('1_3', 0) + bd.get('ge_3', 0)) / n * 100 if n else 0:4.1f}  "
                 f"{ap.get('5xx', '-'):>4}")
        try:
            h1, h2 = a["db"]["172.22.39.240"], b["db"]["172.22.39.240"]
            s.append(f"{(h2['Innodb_rows_read'] - h1['Innodb_rows_read']) / dtt / 1000:10.1f}  "
                     f"{(h2['Innodb_row_lock_waits'] - h1['Innodb_row_lock_waits']) / dtt:6.1f}")
        except Exception:
            s.append(f"{'-':>10}  {'-':>6}")
        try:
            t1, t2 = a["tablet"]["Transactions"], b["tablet"]["Transactions"]
            busy = (t2["TotalTime"] - t1["TotalTime"]) / 1e9 / dtt
            wait = b["tablet"]["FoundRowsPoolWaitCount"] - a["tablet"]["FoundRowsPoolWaitCount"]
            s.append(f"{busy:9.1f}  {wait:4d}")
        except Exception:
            s.append(f"{'-':>9}  {'-':>4}")
        r = b.get("reflag", {})
        s.append(f"{r.get('max_s', '-'):>9}  {r.get('over_60s', '-'):>4}")
        o = b.get("outbox", {}).get("by_status", {}).get("PENDING", {})
        s.append(f"{o.get('n', 0):>11}  {o.get('oldest_s', 0):>4}")
        k = b.get("kafka", {}).get("etask-topic-task-init-request", {}).get("group-task-init", {})
        s.append(f"{k.get('lag', '-'):>13}")
        s.append(f"{b.get('pods', {}).get('cpu_m_total', '-'):>8}")
        print(" | ".join(s))


def _day_range(spec):
    """'2026-12-01:2026-12-05' -> [01 00:00, 06 00:00) ICT; one date = that day."""
    a, _, b = spec.partition(":")
    lo = dt.datetime.fromisoformat(a).replace(tzinfo=TZ)
    hi = dt.datetime.fromisoformat(b or a).replace(tzinfo=TZ) + dt.timedelta(days=1)
    return lo, hi


def compare(a):
    rows = C.load_rows(OUT)
    hours = None if a.all_hours else tuple(int(x) for x in a.hours.split("-"))
    wd = not a.all_hours
    if a.deploy:
        deps = _deploys()
        try:
            (b0, b1), (a0, a1) = C.deploy_windows(C.deploy_marks(rows, deps), a.deploy, a.days, dt.datetime.now(TZ))
        except KeyError as e:
            print(json.dumps({"error": True, "message": str(e)}, ensure_ascii=False))
            return 1
    else:
        if not (a.before and a.after):
            print(json.dumps({"error": True, "message": "cần --deploy V hoặc cả --before D1:D2 và --after D3:D4"},
                             ensure_ascii=False))
            return 1
        (b0, b1), (a0, a1) = _day_range(a.before), _day_range(a.after)
    bef, aft = C.select(rows, b0, b1, hours, wd), C.select(rows, a0, a1, hours, wd)
    A, B = C.aggregate(bef, lo=b0, hi=b1), C.aggregate(aft, lo=a0, hi=a1)
    head = {"before": [b0.isoformat(), b1.isoformat()], "after": [a0.isoformat(), a1.isoformat()],
            "filter": "mọi giờ" if a.all_hours else f"T2–T6, giờ {a.hours}"}
    if a.json:
        print(json.dumps({**head, "before_metrics": A, "after_metrics": B}, ensure_ascii=False, indent=1, default=str))
        return 0
    print(f"trước {b0:%d/%m %H:%M} → {b1:%d/%m %H:%M} · sau {a0:%d/%m %H:%M} → {a1:%d/%m %H:%M} · {head['filter']}")
    if not bef or not aft:
        print("CẢNH BÁO: một bên không có dòng số đo nào — chuỗi etask-capacity chưa phủ khoảng này")
    print(C.render(C.compare_lines(A, B, a.groups)))
    print("SLO: THƯỜNG = >=95% request <200 ms; NẶNG (dashboard, search-project, org/…) = >=95% <1 s; "
          f"route xét khi >= {C.SLO_MIN_REQ} req/giờ")
    return 0


def _deploys():
    f = os.path.join(ROOT, "work", "metrics", "etask-stats", "deploys.jsonl")
    out = []
    if os.path.exists(f):
        for line in open(f, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def install_timer():
    unit = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(unit, exist_ok=True)
    log = os.path.join(ROOT, "temp", "logs", "etask_capacity.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    open(os.path.join(unit, "agentkit-etask-capacity.service"), "w").write(f"""[Unit]
Description=Agent-Skill-Toolkit: số đo năng lực etask prod (API mọi route, DB, slot tx, reference lag, outbox, Kafka, pod) — chỉ đọc

[Service]
Type=oneshot
WorkingDirectory={ROOT}
Environment=PATH={os.path.expanduser('~/.local/bin')}:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUTF8=1
ExecStart={sys.executable} agentkit.py etask_capacity run
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=900
""")
    open(os.path.join(unit, "agentkit-etask-capacity.timer"), "w").write("""[Unit]
Description=Mỗi giờ (phút 17): số đo năng lực etask prod

[Timer]
OnCalendar=*-*-* *:17:00
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "agentkit-etask-capacity.timer"], check=True)
    print("đã cài agentkit-etask-capacity.timer (phút 17 mỗi giờ)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--only", help="phần cần thu, vd api,db")
    rp = sub.add_parser("report")
    rp.add_argument("--date", default=dt.datetime.now(TZ).date().isoformat())
    cp = sub.add_parser("compare", help="so trước/sau theo bản deploy hoặc khoảng ngày (chỉ đọc file)")
    cp.add_argument("--deploy", help="image, vd 0.293.45 (mốc từ etask-stats/deploys.jsonl + pods.image)")
    cp.add_argument("--days", type=float, default=3, help="độ dài tối đa mỗi bên với --deploy (ngày)")
    cp.add_argument("--before", help="D1:D2 (ngày, gồm cả D2)")
    cp.add_argument("--after", help="D3:D4")
    cp.add_argument("--hours", default="8-17", help="giờ làm việc so cùng mức tải (mặc định 8-17, chỉ T2–T6)")
    cp.add_argument("--all-hours", action="store_true", help="không lọc giờ / ngày")
    cp.add_argument("--groups", type=int, default=12, help="số nhóm route hiển thị")
    cp.add_argument("--json", action="store_true")
    sub.add_parser("install-timer")
    a = ap.parse_args()
    if a.cmd == "compare":
        return compare(a)
    if a.cmd == "run":
        return run(set(a.only.split(",")) if a.only else None)
    if a.cmd == "report":
        return report(a.date)
    install_timer()


if __name__ == "__main__":
    sys.exit(main() or 0)
