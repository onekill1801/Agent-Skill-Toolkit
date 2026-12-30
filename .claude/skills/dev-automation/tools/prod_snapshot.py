#!/usr/bin/env python3
"""Chụp số đo prod định kỳ (CHỈ ĐỌC) để có số nền + số trước/sau — mặc định cho notify-central.

Nguồn (đều chỉ đọc):
  - Kibana (console proxy, http://localhost:5601 qua podfwd `kibana-kyta1`):
      ingress `logs-ingress-prod`  → request, p50/p95/p99/max, 5xx theo API
      app     `logs-apps-prod`     → đếm dòng log theo loại lỗi (NPE, Mapper, Kafka lỗi, ...)
  - Kafka UI (`kafka_ui.py`, cấu hình .env)  → in/out msg/s, lag, số message vào DLT
  - kubectl (kubeconfig log-viewer)         → replica, image, restart
  - MySQL prod (podfwd `prod-mysql-notifycentral` → localhost:23326, tài khoản CHỈ ĐỌC trong
    work/secrets/notify-central-prod-ro.cnf) → kích thước bảng nóng, binlog (tăng bao nhiêu / giờ)
    Chỉ đọc METADATA (information_schema, SHOW BINARY LOGS) — không đọc dòng dữ liệu nào.

Retention Kibana ngắn (app ~12 h, ingress ~31 h) ⇒ chạy MỖI GIỜ (`auto`), số lưu bền ở
  work/metrics/<service>/YYYY-MM-DD.jsonl   (1 dòng / giờ, chạy lại cùng giờ ⇒ ghi đè dòng đó)
  work/metrics/<service>/YYYY-MM-DD.day.json (phân vị 24 h của cả ngày, chụp lúc 00:xx hôm sau)
  work/metrics/<service>/deploys.jsonl      (tự ghi khi image đổi — mốc "trước/sau")

Lệnh:
  python prod_snapshot.py hour  [--hour "2026-12-01 10"] [--no-kafka]   # giờ ĐÃ TRỌN gần nhất (giờ VN)
  python prod_snapshot.py day   [--date 2026-11-30]                     # mặc định: hôm qua
  python prod_snapshot.py auto                                          # hour; nếu 00h thì thêm day hôm qua
  python prod_snapshot.py report [--from D] [--to D] [--hours 8-17] [--format md|json]  # bảng theo ngày
  python prod_snapshot.py compare --before D1:D2 --after D3:D4 [--hours 8-17] [--all-days]  # so trước/sau hợp lý
  python prod_snapshot.py note "<chuỗi>"                                 # ghi chú mốc (deploy/thay đổi) vào deploys.jsonl
  python prod_snapshot.py db                                            # thử riêng phần DB, KHÔNG ghi file
  python prod_snapshot.py --service etask-stats auto                    # màn thống kê etask (+ lưu thô MEASURE)
Cấu hình service: mặc định PROFILES["notify-central"]; đè bằng work/metrics/<service>/profile.json.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
WORK = os.environ.get("WORK_DIR") or os.path.join(ROOT, "work")
VN = dt.timezone(dt.timedelta(hours=7))

PROFILES = {
    "notify-central": {
        "kibana_url": "http://localhost:5601",
        "ingress_index": "logs-ingress-prod",
        # wildcard trên field keyword (KHÔNG dùng query_string: dấu / trong path bị hiểu là regex)
        "ingress_paths": ["*notify-central*", "*/services/notify/api/*"],
        "ingress_upstreams": ["fpt-kyta-*", "fpt-econtract-*"],
        "ingress_top_paths": 20,
        "app_index": "logs-apps-prod",
        "app_namespace": "fpt-kyta",
        "app_pod_prefix": "kyta-notify-central",
        # match_phrase trên text đã phân tích: tên lớp phải ĐỦ gói (com.x.Y là 1 token), mức log dính mã ANSI
        "log_kinds": {
            "error": "31mERROR",
            "warn": "WARN",
            "kafka_consumed": "KafkaConsumerKytaNotify mess",
            "kafka_error": "Xử lý Kafka lỗi",
            "npe": "java.lang.NullPointerException",
            "mapper": "com.fis.notifycentral.web.rest.errors.BadRequestAlertException: Mapper",
            "comm_failure": "Communications link failure",
            "query_timeout": "Statement cancelled due to timeout",
            "lock_wait": "Lock wait timeout exceeded",
            "apns_truncated": "vượt giới hạn 4K",
            "push_failed": "com.google.firebase.messaging.FirebaseMessagingException",
            "push_sent": "Sent message to token",
            "push_attempt": "thiết bị cho userId",
            "push_no_device": "Push mobile bỏ qua",
            "bulkhead_rejected": "bulkhead",
        },
        "kafka_cluster": "p-kafka-kyta",
        "kafka_topics": [{"topic": "kyta-notify", "group": "group-id"},
                         {"topic": "notification-report", "group": "group-id"}],
        "kafka_dlt_topics": ["kyta-notify.DLT"],
        "kafka_rate_seconds": 30,
        "kube": {"kubeconfig": "work/kube/fke-cluster-log-viewer.yaml",
                 "context": "cluster-log-viewer@fke-kyta-k8s-prod-rytyp3ed",
                 "namespace": "fpt-kyta", "deployment": "kyta-notify-central"},
        # hot_tables rỗng ⇒ lấy top_tables bảng lớn nhất của schema
        "db": {"host": "127.0.0.1", "port": 23326, "schema": "idaas_notifycentral",
               "defaults_file": "work/secrets/notify-central-prod-ro.cnf", "client": "mysql",
               "hot_tables": [], "top_tables": 10},
    },
    # Màn thống kê etask (02–03/12/2026): đo trước/sau các MR cải tiến logic (!1979/!1980 T1/U2, !1996 P1,
    # !2006/!2008 H1, X3/W1 sau này). Số đo chi tiết = log MEASURE (!1998, cờ etask.dashboard.measure-log) —
    # Kibana chỉ giữ ~1 ngày nên LƯU THÔ mỗi giờ (raw_archive) rồi phân tích bằng etask_stats_measure.py.
    "etask-stats": {
        "kibana_url": "http://localhost:5601",
        "ingress_index": "logs-ingress-prod",
        # có cả biến thể /etask/services/... (gateway path) ⇒ wildcard đầu
        "ingress_paths": ["*/services/etask/api/my-dashboard*", "*/services/etask/api/dashboard*",
                          "*/view-grants/report-orgs*"],
        "ingress_upstreams": ["fpt-kyta-kyta-etask-gateway*"],  # prod đi qua gateway (sandbox = fpt-sanbox-*)
        "ingress_top_paths": 80,
        # /my-dashboard/list-task/<id>/... ⇒ gộp id thành {id} trước khi đếm theo API
        "ingress_path_normalize": [["^/etask/services/", "/services/"],
                                   ["/list-tasks?/[^/]+", "/list-task/{id}"], ["/user/[^/]+/", "/user/{id}/"],
                                   ["/project/[^/]+/", "/project/{id}/"]],
        "app_index": "logs-apps-prod",
        "app_namespace": "fpt-kyta-2",
        "app_pod_prefix": "kyta-etask-",
        "app_pod_exclude_prefixes": ["kyta-etask-gateway"],
        "log_kinds": {
            "error": "31mERROR",
            "measure": "MEASURE",
            "measure_credit_req": "MEASURE credit-req",
            "measure_credit_cache": "MEASURE credit-cache",
            "measure_alloc": "MEASURE alloc",
            "measure_refresh_rejected": "MEASURE credit-refresh",
            "es_allocation": "ES allocation",
            "too_many_buckets": "too_many_buckets_exception",
            "row_limit_300k": "in-memory row count exceeded",
            "directory_cache_error": "ES directory cache",
            "es_socket_timeout": "java.net.SocketTimeoutException",
        },
        # Dòng lưu nguyên (đã bỏ mã ANSI + tiền tố log) — chỉ những dòng KHÔNG chứa giá trị thô (MEASURE băm khoá).
        "raw_archive": {"measure": "MEASURE", "es_allocation": "ES allocation"},
        "raw_archive_max_per_hour": 200000,
        "kafka_topics": [],
        "kube": {"kubeconfig": "work/kube/fke-kyta2-view-cluster-2.yaml",
                 "context": "view-cluster-2@fke-kyta-k8s-02-pfiri04d",
                 "namespace": "fpt-kyta-2", "deployment": "kyta-etask"},
    },
}


# ---------------------------------------------------------------- helpers
def _profile(service):
    p = dict(PROFILES.get(service) or {})
    f = os.path.join(WORK, "metrics", service, "profile.json")
    if os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            p.update(json.load(fh))
    if not p:
        raise SystemExit(json.dumps({"error": True, "message": f"không có profile cho {service}"}))
    return p


def _outdir(service):
    d = os.path.join(WORK, "metrics", service)
    os.makedirs(d, exist_ok=True)
    return d


def _kibana(p, index, body, timeout=120):
    url = f"{p['kibana_url']}/api/console/proxy?path={index}/_search&method=GET"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"kbn-xsrf": "true", "Content-Type": "application/json"})
    # podfwd kibana-kyta1 hay rớt rồi tự nối lại vài giây ⇒ thử lại lỗi kết nối (không thử lại lỗi HTTP)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError) as e:
            if attempt == 3:
                raise
            print(f"kibana: {e} — thử lại sau 15 s", file=sys.stderr)
            time.sleep(15)


def _rng(start, end):
    return {"range": {"@timestamp": {"gte": start.isoformat(), "lt": end.isoformat()}}}


def _pct(v):
    return None if v is None else round(v, 3)


def _ingress(p, start, end):
    pct = {"percentiles": {"field": "nginx.request_time", "percents": [50, 95, 99]}}
    e5 = {"filter": {"range": {"http.response.status_code": {"gte": 500}}}}
    e4 = {"filter": {"range": {"http.response.status_code": {"gte": 400, "lt": 500}}}}
    # Dải thời gian phản hồi: ĐẾM cộng được giữa các giờ/ngày (phân vị thì không cộng được)
    bands = {"range": {"field": "nginx.request_time", "keyed": True, "ranges": [
        {"key": "lt_0_3", "to": 0.3}, {"key": "0_3_1", "from": 0.3, "to": 1},
        {"key": "1_3", "from": 1, "to": 3}, {"key": "3_10", "from": 3, "to": 10}, {"key": "ge_10", "from": 10}]}}
    st = {"terms": {"field": "http.response.status_code", "size": 20}}
    body = {"size": 0, "track_total_hits": True,
            "query": {"bool": {"filter": [
                _rng(start, end),
                {"bool": {"should": [{"wildcard": {"url.path": w}} for w in p["ingress_paths"]],
                          "minimum_should_match": 1}},
                {"bool": {"should": [{"wildcard": {"nginx.upstream.name": w}} for w in p["ingress_upstreams"]],
                          "minimum_should_match": 1}}]}},
            "aggs": {"rt": pct, "mx": {"max": {"field": "nginx.request_time"}}, "e5": e5, "e4": e4,
                     "bands": bands, "st": st, "sum": {"sum": {"field": "nginx.request_time"}},
                     "first": {"min": {"field": "@timestamp"}},
                     "paths": {"terms": {"field": "url.path", "size": p["ingress_top_paths"]},
                               "aggs": {"rt": pct, "mx": {"max": {"field": "nginx.request_time"}},
                                        "e5": e5, "e4": e4, "bands": bands,
                                        "sum": {"sum": {"field": "nginx.request_time"}}}}}}
    d = _kibana(p, p["ingress_index"], body)
    if "error" in d:
        raise RuntimeError(json.dumps(d["error"].get("root_cause", d["error"]), ensure_ascii=False)[:300])
    a = d["aggregations"]

    def one(x, n):
        v = x["rt"]["values"]
        return {"requests": n, "p50": _pct(v.get("50.0")), "p95": _pct(v.get("95.0")),
                "p99": _pct(v.get("99.0")), "max": _pct(x["mx"]["value"]),
                "4xx": x["e4"]["doc_count"], "5xx": x["e5"]["doc_count"],
                "time_sum_s": round(x["sum"]["value"] or 0, 1),
                "bands": {k: b["doc_count"] for k, b in x["bands"]["buckets"].items()}}

    out = one(a, d["hits"]["total"]["value"])
    out["status"] = {str(int(b["key"])): b["doc_count"] for b in a["st"]["buckets"]}
    first = a["first"].get("value_as_string")
    # dữ liệu bắt đầu muộn hơn đầu khoảng > 5 phút ⇒ retention đã cắt mất phần đầu, số KHÔNG đủ khoảng
    out["coverage_from"] = first
    out["complete"] = bool(first) and dt.datetime.fromisoformat(first.replace("Z", "+00:00")) <= start + dt.timedelta(minutes=5)
    out["by_path"] = {b["key"]: one(b, b["doc_count"]) for b in a["paths"]["buckets"]}
    norm = p.get("ingress_path_normalize")
    if norm:  # gộp path có id: cộng số đếm; nhóm gộp > 1 path thì bỏ phân vị (không cộng được)
        groups = {}
        for k, v in out["by_path"].items():
            nk = k
            for pat, rep in norm:
                nk = re.sub(pat, rep, nk)
            groups.setdefault(nk, []).append(v)
        merged = {}
        for nk, vs in groups.items():
            if len(vs) == 1:
                merged[nk] = vs[0]
                continue
            bands = {}
            for v in vs:
                for bk, bv in v["bands"].items():
                    bands[bk] = bands.get(bk, 0) + bv
            merged[nk] = {"requests": sum(v["requests"] for v in vs), "4xx": sum(v["4xx"] for v in vs),
                          "5xx": sum(v["5xx"] for v in vs), "max": max((v["max"] or 0) for v in vs),
                          "time_sum_s": round(sum(v["time_sum_s"] for v in vs), 1), "bands": bands,
                          "merged_paths": len(vs)}
        out["by_path_raw"] = out["by_path"]  # giữ p95 từng biến thể
        out["by_path"] = merged
    return out


def _app_query(p, start, end, phrase=None):
    f = [_rng(start, end), {"term": {"kubernetes.pod_namespace": p["app_namespace"]}},
         {"prefix": {"kubernetes.pod_name": p["app_pod_prefix"]}}]
    if phrase:
        f.append({"match_phrase": {"message": phrase}})
    q = {"filter": f}
    if p.get("app_pod_exclude_prefixes"):
        q["must_not"] = [{"prefix": {"kubernetes.pod_name": x}} for x in p["app_pod_exclude_prefixes"]]
    return {"bool": q}


_ANSI = re.compile(r"\x1b\[[0-9;]*m|\[[0-9;]*m")


def _archive_raw(p, start, end, outdir):
    """Lưu nguyên các dòng log khớp raw_archive (search_after, có trần) → raw/<ngày>/<HH>-<tên>.jsonl.gz.
    Mỗi dòng: {"ts", "pod" (5 ký tự cuối), "msg" (bỏ ANSI + tiền tố logger, từ cụm khớp trở đi)}."""
    import gzip
    res = {}
    cap = int(p.get("raw_archive_max_per_hour", 200000))
    ddir = os.path.join(outdir, "raw", start.strftime("%Y-%m-%d"))
    os.makedirs(ddir, exist_ok=True)
    for name, phrase in (p.get("raw_archive") or {}).items():
        rows, after = [], None
        while len(rows) < cap:
            body = {"size": 5000, "_source": ["@timestamp", "message", "kubernetes.pod_name"],
                    "sort": [{"@timestamp": "asc"}, {"_doc": "asc"}],
                    "query": _app_query(p, start, end, phrase), "track_total_hits": False}
            if after:
                body["search_after"] = after
            d = _kibana(p, p["app_index"], body)
            if "error" in d:
                raise RuntimeError(json.dumps(d["error"].get("root_cause", d["error"]), ensure_ascii=False)[:300])
            hits = d["hits"]["hits"]
            if not hits:
                break
            for h in hits:
                src = h["_source"]
                msg = _ANSI.sub("", src.get("message") or "")
                i = msg.find(phrase)
                rows.append({"ts": src.get("@timestamp"),
                             "pod": ((src.get("kubernetes") or {}).get("pod_name") or "")[-5:],
                             "msg": (msg[i:] if i >= 0 else msg).strip()})
            after = hits[-1]["sort"]
        path = os.path.join(ddir, f"{start.strftime('%H')}-{name}.jsonl.gz")
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
        res[name] = {"lines": len(rows), "truncated": len(rows) >= cap}
    return res


def _app_logs(p, start, end):
    filters = {k: {"match_phrase": {"message": v}} for k, v in p["log_kinds"].items()}
    body = {"size": 0, "track_total_hits": True, "query": _app_query(p, start, end),
            "aggs": {"k": {"filters": {"filters": filters}},
                     "first": {"min": {"field": "@timestamp"}}}}
    d = _kibana(p, p["app_index"], body)
    if "error" in d:
        raise RuntimeError(json.dumps(d["error"].get("root_cause", d["error"]), ensure_ascii=False)[:300])
    a = d["aggregations"]
    first = a["first"].get("value_as_string")
    complete = bool(first) and dt.datetime.fromisoformat(first.replace("Z", "+00:00")) <= start + dt.timedelta(minutes=5)
    return {"lines": d["hits"]["total"]["value"],
            "kinds": {k: v["doc_count"] for k, v in a["k"]["buckets"].items()},
            "retention_ok": complete}


def _kafka(p):
    sys.path.insert(0, HERE)
    import kafka_ui as ku  # noqa: E402  (dùng lại login/session của tool có sẵn)
    import urllib.parse as up
    ku._ensure_login()
    cl = p["kafka_cluster"]
    topics = []
    snaps = []
    for t in p["kafka_topics"]:
        d, a = ku._group_snapshot(cl, t["group"], t["topic"])
        snaps.append((t, a, d))
    t0 = time.time()
    dlt0 = {}
    for t in p.get("kafka_dlt_topics", []):
        dlt0[t] = _topic_end(ku, up, cl, t)
    time.sleep(p.get("kafka_rate_seconds", 30))
    dtm = time.time() - t0
    for t, a, d in snaps:
        _, b = ku._group_snapshot(cl, t["group"], t["topic"])
        tin = sum((b[k]["end"] or 0) - (a[k]["end"] or 0) for k in b if k in a)
        tout = sum((b[k]["current"] or 0) - (a[k]["current"] or 0) for k in b if k in a)
        lags = [v["lag"] or 0 for v in b.values()]
        topics.append({"topic": t["topic"], "group": t["group"], "state": d.get("state"),
                       "members": d.get("members"), "lag_total": sum(lags), "lag_max_partition": max(lags or [0]),
                       "in_per_s": round(tin / dtm, 2), "out_per_s": round(tout / dtm, 2),
                       "end_offset_total": sum(v["end"] or 0 for v in b.values()),
                       "current_offset_total": sum(v["current"] or 0 for v in b.values())})
    dlt = {t: {"end_offset_total": v} for t, v in dlt0.items()}
    return {"topics": topics, "dlt": dlt}


def _topic_end(ku, up, cl, topic):
    try:
        _, b = ku._req("GET", f"/api/clusters/{up.quote(cl)}/topics/{up.quote(topic)}")
        d = json.loads(b)
        return sum((x.get("offsetMax") or 0) for x in d.get("partitions") or [])
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


def _kube(p):
    k = p["kube"]
    cmd = ["kubectl", "--kubeconfig", os.path.join(ROOT, k["kubeconfig"]), "--context", k["context"],
           "-n", k["namespace"]]
    dep = json.loads(subprocess.run(cmd + ["get", "deploy", k["deployment"], "-o", "json"],
                                    capture_output=True, text=True, timeout=60, check=True).stdout)
    c0 = dep["spec"]["template"]["spec"]["containers"][0]
    sel = ",".join(f"{a}={b}" for a, b in dep["spec"]["selector"]["matchLabels"].items())
    pods = json.loads(subprocess.run(cmd + ["get", "pods", "-l", sel, "-o", "json"],
                                     capture_output=True, text=True, timeout=60, check=True).stdout)
    plist = []
    for po in pods["items"]:
        cs = [c for c in po["status"].get("containerStatuses", []) if c["name"] == c0["name"]]
        plist.append({"name": po["metadata"]["name"][-5:], "phase": po["status"].get("phase"),
                      "restarts": cs[0]["restartCount"] if cs else None,
                      "last_terminated": ((cs[0].get("lastState") or {}).get("terminated") or {}).get("reason") if cs else None,
                      "started": po["status"].get("startTime")})
    return {"image": c0["image"].rsplit(":", 1)[-1], "replicas": dep["spec"].get("replicas"),
            "ready": dep["status"].get("readyReplicas"), "resources": c0.get("resources"), "pods": plist}


_IDENT = re.compile(r"[A-Za-z0-9_]+")


def _mysql(d, sql):
    cnf = os.path.join(ROOT, d["defaults_file"])
    if not os.path.exists(cnf):
        raise FileNotFoundError(f"thiếu {cnf} — tạo file [client] user=/password= (tài khoản CHỈ ĐỌC), chmod 600")
    # --defaults-extra-file phải là tham số ĐẦU TIÊN; mật khẩu không lộ trên dòng lệnh (ps)
    cmd = [d.get("client", "mysql"), f"--defaults-extra-file={cnf}", "-h", d["host"], "-P", str(d["port"]),
           "--batch", "--skip-column-names", "--connect-timeout=10", "-e", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:300])
    return [x.split("\t") for x in r.stdout.splitlines() if x]


def _mb(v):
    return round(int(v or 0) / 1048576, 1)


def _db(p):
    d = p["db"]
    names = [d["schema"]] + list(d.get("hot_tables") or [])
    if not all(_IDENT.fullmatch(x) for x in names):
        raise ValueError(f"tên schema/bảng không hợp lệ: {names}")
    where = f"table_schema = '{d['schema']}' AND table_type = 'BASE TABLE'"
    if d.get("hot_tables"):
        where += " AND table_name IN (" + ",".join(f"'{t}'" for t in d["hot_tables"]) + ")"
    # MySQL 8 cache số liệu information_schema.TABLES tới 24 h (information_schema_stats_expiry) ⇒ tắt cho phiên này.
    # table_rows của InnoDB là ƯỚC LƯỢNG; data_length/index_length là dung lượng trang đã cấp phát.
    rows = _mysql(d, "SET SESSION information_schema_stats_expiry = 0; "
                     "SELECT table_name, table_rows, data_length, index_length, data_free FROM information_schema.TABLES "
                     f"WHERE {where} ORDER BY data_length + index_length DESC LIMIT {int(d.get('top_tables', 10))}")
    tables = {r[0]: {"rows_est": int(r[1] if r[1] != "NULL" else 0), "data_mb": _mb(r[2]),
                     "index_mb": _mb(r[3]), "free_mb": _mb(r[4])} for r in rows}
    out = {"tables": tables, "total_mb": round(sum(t["data_mb"] + t["index_mb"] for t in tables.values()), 1)}
    # SHOW BINARY LOGS cần quyền REPLICATION CLIENT — thiếu quyền thì vẫn giữ số bảng
    try:
        files = {r[0]: int(r[1]) for r in _mysql(d, "SHOW BINARY LOGS")}
        exp = _mysql(d, "SELECT @@binlog_expire_logs_seconds")
        out["binlog"] = {"files": files, "total_mb": _mb(sum(files.values())),
                         "expire_s": int(exp[0][0]) if exp else None}
    except RuntimeError as e:
        out["binlog"] = {"error": str(e)}
    return out


def _safe(name, fn, *a):
    try:
        return fn(*a)
    except (urllib.error.URLError, OSError, subprocess.SubprocessError, ValueError, KeyError,
            RuntimeError) as e:
        return {"error": f"{name}: {type(e).__name__}: {e}"}


def _rewrite_jsonl(path, key, rec):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
    rows = [r for r in rows if r.get(key) != rec[key]] + [rec]
    rows.sort(key=lambda r: r.get(key) or "")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _last_image(outdir):
    f = os.path.join(outdir, "deploys.jsonl")
    if not os.path.exists(f):
        return None
    last = None
    with open(f, encoding="utf-8") as fh:
        for x in fh:
            if x.strip():
                r = json.loads(x)
                if r.get("image"):
                    last = r["image"]
    return last


# ---------------------------------------------------------------- commands
def cmd_hour(args):
    p = _profile(args.service)
    if args.hour:
        start = dt.datetime.strptime(args.hour, "%Y-%m-%d %H").replace(tzinfo=VN)
    else:
        start = dt.datetime.now(VN).replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    end = start + dt.timedelta(hours=1)
    rec = {"hour": start.strftime("%Y-%m-%d %H:00"), "taken_at": dt.datetime.now(VN).isoformat(timespec="seconds"),
           "ingress": _safe("ingress", _ingress, p, start, end),
           "app_logs": _safe("app_logs", _app_logs, p, start, end)}
    live = start + dt.timedelta(hours=2) > dt.datetime.now(VN)  # kafka/kube = trạng thái hiện tại
    if live and not args.no_kafka and p.get("kafka_topics"):
        rec["kafka"] = _safe("kafka", _kafka, p)
    if p.get("raw_archive"):
        rec["raw"] = _safe("raw", _archive_raw, p, start, end, _outdir(args.service))
    if live:
        rec["kube"] = _safe("kube", _kube, p)
        if p.get("db"):
            rec["db"] = _safe("db", _db, p)
    out = _outdir(args.service)
    _rewrite_jsonl(os.path.join(out, start.strftime("%Y-%m-%d") + ".jsonl"), "hour", rec)
    img = (rec.get("kube") or {}).get("image")
    last = _last_image(out)
    if img and img != last:
        note = "baseline: lần chụp đầu" if last is None else f"auto: image đổi {last} → {img}"
        with open(os.path.join(out, "deploys.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": rec["taken_at"], "image": img, "note": note}, ensure_ascii=False) + "\n")
    errs = [k for k in ("ingress", "app_logs", "kafka", "kube", "db", "raw") if isinstance(rec.get(k), dict) and "error" in rec[k]]
    return {"ok": not errs, "hour": rec["hour"], "errors": {k: rec[k]["error"] for k in errs},
            "file": os.path.join(out, start.strftime("%Y-%m-%d") + ".jsonl")}


def cmd_day(args):
    p = _profile(args.service)
    d = dt.date.fromisoformat(args.date) if args.date else (dt.datetime.now(VN).date() - dt.timedelta(days=1))
    start = dt.datetime.combine(d, dt.time(0), VN)
    end = start + dt.timedelta(days=1)
    rec = {"date": d.isoformat(), "taken_at": dt.datetime.now(VN).isoformat(timespec="seconds"),
           "ingress": _safe("ingress", _ingress, p, start, end),
           "ingress_business_hours": _safe("ingress", _ingress, p, start + dt.timedelta(hours=8),
                                           start + dt.timedelta(hours=17))}
    path = os.path.join(_outdir(args.service), d.isoformat() + ".day.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False, indent=1)
    return {"ok": "error" not in rec["ingress"], "date": rec["date"], "file": path,
            "requests": rec["ingress"].get("requests")}


def cmd_auto(args):
    res = {"hour": cmd_hour(args)}
    if dt.datetime.now(VN).hour == 0:
        args.date = None
        res["day"] = cmd_day(args)
    return res


def _load_hours(service, d):
    f = os.path.join(WORK, "metrics", service, d.isoformat() + ".jsonl")
    if not os.path.exists(f):
        return []
    with open(f, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


# ---------------------------------------------------------------- so sánh trước/sau
# Nguyên tắc (để so "hợp lý"):
#  1. Chỉ so cùng khung giờ (mặc định 08–17h) + ngày làm việc (T2–T6), bỏ ngày lễ trong profile `holidays`.
#  2. Bỏ giờ thiếu dữ liệu (ingress không đủ khoảng / log bị retention cắt) và giờ có deploy (deploys.jsonl).
#  3. Dùng số CỘNG ĐƯỢC: tỉ lệ request > 1 s / > 3 s, thời gian TB, lỗi / 1.000 request — không lấy trung bình phân vị.
#     p95 chỉ báo dạng trung vị các p95 theo giờ.
#  4. Chuẩn hoá theo tải: chia giờ thành 3 mức tải theo số request/giờ của giai đoạn TRƯỚC, so trong cùng mức.
#  5. Dao động: tính chỉ số theo từng ngày của giai đoạn trước → [min, max]; giai đoạn sau nằm ngoài ⇒ "vượt dao động".
#  6. Số từ log (push, NPE…) phụ thuộc câu log của code ⇒ đổi code có thể đổi câu log; ingress + Kafka không phụ thuộc code.

KEY_PATHS = {"v2_filter": "/idaas-notifies/v2/filter", "v3_filter": "/idaas-notifies/v3/filter",
             "edlm_filter": "/edlm/services/notify-central/api/idaas-notifies/filter"}


def _load_range(service, d0, d1):
    out = []
    d = d0
    while d <= d1:
        out += _load_hours(service, d)
        d += dt.timedelta(days=1)
    out.sort(key=lambda r: r["hour"])
    return out


def _deploy_hours(service):
    f = os.path.join(WORK, "metrics", service, "deploys.jsonl")
    hs = set()
    if os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            for x in fh:
                if x.strip():
                    r = json.loads(x)
                    if (r.get("note") or "").startswith("baseline") or r.get("exclude") is False:
                        continue
                    at = dt.datetime.fromisoformat(r["at"]).astimezone(VN)
                    for k in (-1, 0):  # giờ trước lúc chụp phát hiện + giờ đó
                        hs.add((at.replace(minute=0, second=0, microsecond=0)
                                + dt.timedelta(hours=k)).strftime("%Y-%m-%d %H:00"))
    return hs


def _kafka_rates(hours):
    """message/giờ = hiệu current_offset giữa 2 lần chụp liền kề (≈ 1 h), gán cho giờ của lần sau."""
    prev = None
    for h in hours:
        k = h.get("kafka") or {}
        t = next((x for x in k.get("topics") or [] if x.get("topic") == "kyta-notify"), None)
        dlt = sum(v.get("end_offset_total") or 0 for v in (k.get("dlt") or {}).values()
                  if isinstance(v.get("end_offset_total"), int))
        cur = {"at": h.get("taken_at"), "cur": (t or {}).get("current_offset_total"), "dlt": dlt if k.get("dlt") else None}
        if prev and cur["cur"] and prev["cur"] and cur["at"] and prev["at"]:
            el = (dt.datetime.fromisoformat(cur["at"]) - dt.datetime.fromisoformat(prev["at"])).total_seconds() / 3600
            if 0.5 <= el <= 1.5:
                h["_kafka_msgs_h"] = (cur["cur"] - prev["cur"]) / el
                if cur["dlt"] is not None and prev["dlt"] is not None:
                    h["_dlt_msgs_h"] = (cur["dlt"] - prev["dlt"]) / el
        prev = cur
    return hours


def _binlog_rates(hours):
    """byte binlog/giờ giữa 2 lần chụp liền kề: file cũ tính phần lớn thêm, file mới tính cả file;
    file bị purge không trừ (purge không phải tải ghi)."""
    prev = None
    for h in hours:
        b = (h.get("db") or {}).get("binlog") or {}
        cur = {"at": h.get("taken_at"), "files": b.get("files")}
        if prev and cur["files"] and prev["files"] and cur["at"] and prev["at"]:
            el = (dt.datetime.fromisoformat(cur["at"]) - dt.datetime.fromisoformat(prev["at"])).total_seconds() / 3600
            if 0.5 <= el <= 1.5:
                grow = sum(max(0, s - prev["files"].get(f, 0)) for f, s in cur["files"].items())
                h["_binlog_bytes_h"] = grow / el
        prev = cur
    return hours


def _select(p, hours, h0, h1, weekdays, deploy_hours):
    hol = set(p.get("holidays") or [])
    sel, dropped = [], {"ngoài_giờ": 0, "cuối_tuần/lễ": 0, "thiếu_dữ_liệu": 0, "giờ_deploy": 0}
    for h in hours:
        t = dt.datetime.strptime(h["hour"], "%Y-%m-%d %H:%M")
        if not (h0 <= t.hour < h1):
            dropped["ngoài_giờ"] += 1
            continue
        if weekdays and (t.weekday() >= 5 or t.strftime("%Y-%m-%d") in hol):
            dropped["cuối_tuần/lễ"] += 1
            continue
        ing = h.get("ingress") or {}
        if "error" in ing or ing.get("complete") is False or not ing.get("bands"):
            dropped["thiếu_dữ_liệu"] += 1
            continue
        if h["hour"] in deploy_hours:
            dropped["giờ_deploy"] += 1
            continue
        sel.append(h)
    return sel, dropped


def _ratio(a, b, k=1.0):
    return None if not b else round(k * a / b, 3)


def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    return round(xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2, 3)


def _agg(hours):
    """Chỉ số của một tập giờ — mọi tỉ lệ tính từ tổng (cộng được)."""
    if not hours:
        return {}
    req = sum(h["ingress"]["requests"] for h in hours)
    band = lambda k: sum(h["ingress"]["bands"].get(k, 0) for h in hours)  # noqa: E731
    st = lambda c: sum(int((h["ingress"].get("status") or {}).get(c, 0)) for h in hours)  # noqa: E731
    e5 = sum(h["ingress"]["5xx"] for h in hours)
    tsum = sum(h["ingress"].get("time_sum_s") or 0 for h in hours)
    m = {"giờ_mẫu": len(hours), "request_TB/giờ": round(req / len(hours)),
         "thời_gian_TB_ms": _ratio(tsum, req, 1000),
         "%_>1s": _ratio(band("1_3") + band("3_10") + band("ge_10"), req, 100),
         "%_>3s": _ratio(band("3_10") + band("ge_10"), req, 100),
         "%_>=10s": _ratio(band("ge_10"), req, 100),
         "p95_trung_vị_giờ_s": _median(h["ingress"].get("p95") for h in hours),
         "5xx/1000req": _ratio(e5, req, 1000), "499/1000req": _ratio(st("499"), req, 1000),
         "502-504/1000req": _ratio(st("502") + st("503") + st("504"), req, 1000)}
    for name, frag in KEY_PATHS.items():
        ph = [(h, v) for h in hours for k, v in (h["ingress"].get("by_path") or {}).items() if k.endswith(frag)
              and (name != "v2_filter" or "/workspace/" not in k)]
        r = sum(v["requests"] for _, v in ph)
        if r and all(v.get("bands") for _, v in ph):
            b = lambda k: sum(v["bands"].get(k, 0) for _, v in ph)  # noqa: E731
            m[f"{name}:request_TB/giờ"] = round(r / len(hours))
            m[f"{name}:thời_gian_TB_ms"] = _ratio(sum(v.get("time_sum_s") or 0 for _, v in ph), r, 1000)
            m[f"{name}:%_>1s"] = _ratio(b("1_3") + b("3_10") + b("ge_10"), r, 100)
            m[f"{name}:%_>3s"] = _ratio(b("3_10") + b("ge_10"), r, 100)
            m[f"{name}:p95_trung_vị_giờ_s"] = _median(v.get("p95") for _, v in ph)
            m[f"{name}:5xx/1000req"] = _ratio(sum(v["5xx"] for _, v in ph), r, 1000)
    kh = [h["_kafka_msgs_h"] for h in hours if h.get("_kafka_msgs_h") is not None]
    if kh:
        m["kafka_msg_TB/giờ"] = round(sum(kh) / len(kh))
    dl = [h["_dlt_msgs_h"] for h in hours if h.get("_dlt_msgs_h") is not None]
    if dl and kh:
        m["DLT/1000msg"] = _ratio(sum(dl), sum(kh[:len(dl)]), 1000)
    lags = [t.get("lag_total") for h in hours for t in ((h.get("kafka") or {}).get("topics") or [])
            if t.get("topic") == "kyta-notify"]
    if lags:
        m["kafka_lag_max"] = max(lags)
    lh = [h for h in hours if (h.get("app_logs") or {}).get("retention_ok")]
    if lh:
        kk = lambda k: sum(h["app_logs"]["kinds"].get(k, 0) for h in lh)  # noqa: E731
        cons = kk("kafka_consumed")
        m["log:giờ_mẫu"] = len(lh)
        m["log:kafka_lỗi/1000msg"] = _ratio(kk("kafka_error"), cons, 1000)
        m["log:npe/1000msg"] = _ratio(kk("npe"), cons, 1000)
        m["log:mapper/1000msg"] = _ratio(kk("mapper"), cons, 1000)
        m["log:query_timeout/giờ"] = round(kk("query_timeout") / len(lh), 1)
        m["log:mất_kết_nối_DB/giờ"] = round(kk("comm_failure") / len(lh), 1)
        m["log:lock_wait/giờ"] = round(kk("lock_wait") / len(lh), 1)
        m["log:push_gửi/giờ"] = round(kk("push_sent") / len(lh))
        m["log:push_lỗi/1000push"] = _ratio(kk("push_failed"), kk("push_sent") + kk("push_failed"), 1000)
        m["log:dòng_log/msg"] = _ratio(sum(h["app_logs"]["lines"] for h in lh), cons)
    bl = [h["_binlog_bytes_h"] for h in hours if h.get("_binlog_bytes_h") is not None]
    if bl:
        m["binlog_MB/giờ"] = round(sum(bl) / len(bl) / 1048576, 1)
        m["binlog_MB_cộng"] = round(sum(bl) / 1048576, 1)  # --hours 0-24 --all-days ⇒ MB/ngày
    sz = [h["db"]["total_mb"] for h in hours if isinstance((h.get("db") or {}).get("total_mb"), (int, float))]
    if sz:
        m["db:bảng_nóng_MB"] = sz[-1]
    rs = [sum(p_.get("restarts") or 0 for p_ in (h.get("kube") or {}).get("pods") or []) for h in hours if h.get("kube")]
    if rs:
        m["restart_tăng"] = max(rs) - min(rs)
        m["replica"] = sorted({(h.get("kube") or {}).get("replicas") for h in hours} - {None})
        m["image"] = sorted({(h.get("kube") or {}).get("image") for h in hours} - {None})
    return m


LOWER_IS_BETTER = ("thời_gian", "%_", "p95", "/1000", "timeout", "mất_kết_nối", "lock_wait", "lag", "restart", "dòng_log",
                   "binlog", "bảng_nóng")


def _verdict(key, before_days, after_val):
    vals = [v for v in before_days if isinstance(v, (int, float))]
    if not isinstance(after_val, (int, float)) or len(vals) < 2:
        return "chưa đủ ngày để biết dao động"
    lo, hi = min(vals), max(vals)
    if lo <= after_val <= hi:
        return f"trong dao động [{lo}, {hi}]"
    better = (after_val < lo) if any(t in key for t in LOWER_IS_BETTER) else (after_val > hi)
    return ("TỐT HƠN" if better else "XẤU HƠN") + f" (ngoài [{lo}, {hi}])"


def _pct_change(b, a):
    if not isinstance(b, (int, float)) or not isinstance(a, (int, float)) or b == 0:
        return ""
    return f"{(a - b) / b * 100:+.0f}%"


def cmd_compare(args):
    p = _profile(args.service)
    h0, h1 = (int(x) for x in args.hours.split("-"))
    dep = set() if args.keep_deploy_hours else _deploy_hours(args.service)
    win = {}
    for name, spec in (("trước", args.before), ("sau", args.after)):
        d0, d1 = (dt.date.fromisoformat(x) for x in spec.split(":"))
        hrs = _binlog_rates(_kafka_rates(_load_range(args.service, d0, d1)))
        sel, dropped = _select(p, hrs, h0, h1, not args.all_days, dep)
        win[name] = {"range": spec, "hours": sel, "dropped": dropped}
    B, A = win["trước"]["hours"], win["sau"]["hours"]
    mb, ma = _agg(B), _agg(A)
    # dao động theo ngày của giai đoạn trước
    by_day = {}
    for h in B:
        by_day.setdefault(h["hour"][:10], []).append(h)
    day_m = [_agg(v) for v in by_day.values() if len(v) >= 3]
    # chuẩn hoá tải: 3 mức theo request/giờ giai đoạn trước
    loads = sorted(h["ingress"]["requests"] for h in B)
    bands = []
    if len(loads) >= 6:
        c1, c2 = loads[len(loads) // 3], loads[2 * len(loads) // 3]
        for nm, lo, hi in (("tải thấp", 0, c1), ("tải vừa", c1, c2), ("tải cao", c2, float("inf"))):
            fb = [h for h in B if lo <= h["ingress"]["requests"] < hi]
            fa = [h for h in A if lo <= h["ingress"]["requests"] < hi]
            bands.append({"mức": nm, "request/giờ": f"{lo}–{'∞' if hi == float('inf') else hi}",
                          "trước": _agg(fb), "sau": _agg(fa)})
    res = {"service": args.service, "khung_giờ": args.hours, "chỉ_ngày_làm_việc": not args.all_days,
           "trước": {"range": args.before, "giờ_dùng": len(B), "bỏ": win["trước"]["dropped"], "ngày": len(by_day)},
           "sau": {"range": args.after, "giờ_dùng": len(A), "bỏ": win["sau"]["dropped"]},
           "chỉ_số": {k: {"trước": mb.get(k), "sau": ma.get(k), "đổi": _pct_change(mb.get(k), ma.get(k)),
                          "đánh_giá": _verdict(k, [d.get(k) for d in day_m], ma.get(k))}
                      for k in list(dict.fromkeys(list(mb) + list(ma)))},
           "theo_mức_tải": [{"mức": x["mức"], "request/giờ": x["request/giờ"],
                             **{k: {"trước": x["trước"].get(k), "sau": x["sau"].get(k)}
                                for k in ("giờ_mẫu", "thời_gian_TB_ms", "%_>1s", "%_>3s", "5xx/1000req",
                                          "v2_filter:%_>1s", "v3_filter:%_>1s")}} for x in bands]}
    if args.format == "json":
        return res
    L = [f"## So sánh {args.service}: trước {args.before} ↔ sau {args.after}",
         f"Khung {args.hours}h, {'chỉ ngày làm việc' if not args.all_days else 'mọi ngày'}; "
         f"giờ dùng: trước {len(B)} ({len(by_day)} ngày), sau {len(A)}. "
         f"Bỏ trước={win['trước']['dropped']} sau={win['sau']['dropped']}", "",
         "| Chỉ số | Trước | Sau | Đổi | Đánh giá (so dao động theo ngày của giai đoạn trước) |", "|---|---|---|---|---|"]
    for k, v in res["chỉ_số"].items():
        L.append(f"| {k} | {v['trước']} | {v['sau']} | {v['đổi']} | {v['đánh_giá']} |")
    if bands:
        L += ["", "### Cùng mức tải (giờ có số request/giờ tương đương)",
              "| Mức | request/giờ | giờ mẫu T/S | TB ms T/S | %>1s T/S | %>3s T/S | 5xx/1000 T/S | v2 %>1s T/S | v3 %>1s T/S |",
              "|---|---|---|---|---|---|---|---|---|"]
        for x in res["theo_mức_tải"]:
            c = lambda k: f"{x[k]['trước']} / {x[k]['sau']}"  # noqa: E731
            L.append(f"| {x['mức']} | {x['request/giờ']} | {c('giờ_mẫu')} | {c('thời_gian_TB_ms')} | {c('%_>1s')} | "
                     f"{c('%_>3s')} | {c('5xx/1000req')} | {c('v2_filter:%_>1s')} | {c('v3_filter:%_>1s')} |")
    L += ["", "Ghi chú: số `log:*` phụ thuộc câu log của code (đổi code có thể đổi câu log) — ưu tiên ingress + Kafka "
              "khi kết luận. Cần ≥ 5 ngày làm việc mỗi bên để mức dao động có ý nghĩa."]
    print("\n".join(L))
    return None


def cmd_report(args):
    """Bảng theo NGÀY (khung giờ + ngày làm việc như compare) — xem xu hướng, chọn mốc trước/sau."""
    p = _profile(args.service)
    h0, h1 = (int(x) for x in args.hours.split("-"))
    today = dt.datetime.now(VN).date()
    d0 = dt.date.fromisoformat(args.date_from) if args.date_from else today - dt.timedelta(days=13)
    d1 = dt.date.fromisoformat(args.date_to) if args.date_to else today
    hrs = _binlog_rates(_kafka_rates(_load_range(args.service, d0, d1)))
    dep = _deploy_hours(args.service)
    rows = []
    days = sorted({h["hour"][:10] for h in hrs})
    for d in days:
        sel, dropped = _select(p, [h for h in hrs if h["hour"].startswith(d)], h0, h1, False, dep)
        m = _agg(sel)
        if m:
            rows.append({"ngày": d, "thứ": "T" + str(dt.date.fromisoformat(d).weekday() + 2).replace("T8", "CN"), **m})
    if args.format == "json":
        return {"service": args.service, "khung_giờ": args.hours, "days": rows}
    cols = ["ngày", "thứ", "giờ_mẫu", "image", "request_TB/giờ", "thời_gian_TB_ms", "%_>1s", "%_>3s",
            "p95_trung_vị_giờ_s", "5xx/1000req", "v2_filter:%_>1s", "v3_filter:%_>1s", "kafka_msg_TB/giờ",
            "kafka_lag_max", "log:kafka_lỗi/1000msg", "log:query_timeout/giờ", "log:push_gửi/giờ",
            "binlog_MB/giờ", "db:bảng_nóng_MB"]
    L = [f"Khung {args.hours}h (giờ thiếu dữ liệu / giờ deploy đã bỏ)", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        L.append("| " + " | ".join(",".join(map(str, r[c])) if isinstance(r.get(c), list) else
                                    ("" if r.get(c) is None else str(r[c])) for c in cols) + " |")
    print("\n".join(L))
    return None


def cmd_db(args):
    return _safe("db", _db, _profile(args.service))


def cmd_note(args):
    out = _outdir(args.service)
    rec = {"at": dt.datetime.now(VN).isoformat(timespec="seconds"), "note": args.text}
    with open(os.path.join(out, "deploys.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"ok": True, **rec}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--service", default="notify-central")
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hour")
    h.add_argument("--hour")
    h.add_argument("--no-kafka", action="store_true")
    dd = sub.add_parser("day")
    dd.add_argument("--date")
    a = sub.add_parser("auto")
    a.add_argument("--no-kafka", action="store_true")
    a.add_argument("--hour", default=None)
    r = sub.add_parser("report")
    r.add_argument("--hours", default="8-17")
    r.add_argument("--from", dest="date_from")
    r.add_argument("--to", dest="date_to")
    r.add_argument("--format", choices=["md", "json"], default="md")
    c = sub.add_parser("compare", help="so trước/sau: cùng khung giờ, ngày làm việc, cùng mức tải, so với dao động")
    c.add_argument("--before", required=True, help="YYYY-MM-DD:YYYY-MM-DD")
    c.add_argument("--after", required=True, help="YYYY-MM-DD:YYYY-MM-DD")
    c.add_argument("--hours", default="8-17")
    c.add_argument("--all-days", action="store_true", help="tính cả cuối tuần/lễ")
    c.add_argument("--keep-deploy-hours", action="store_true")
    c.add_argument("--format", choices=["md", "json"], default="md")
    sub.add_parser("db", help="thử riêng phần DB (chỉ đọc metadata), KHÔNG ghi file")
    n = sub.add_parser("note")
    n.add_argument("text")
    args = ap.parse_args()
    res = {"hour": cmd_hour, "day": cmd_day, "auto": cmd_auto, "report": cmd_report, "compare": cmd_compare, "note": cmd_note,
           "db": cmd_db}[args.cmd](args)
    if res is not None:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
