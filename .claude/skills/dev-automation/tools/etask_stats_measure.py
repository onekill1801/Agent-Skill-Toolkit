#!/usr/bin/env python3
"""Phân tích số đo màn thống kê etask prod (CHỈ ĐỌC file local) — số liệu cho cải tiến logic (X3/W1/U2/H1/T1/P1).

Dữ liệu do job `prod_snapshot --service etask-stats auto` (timer agentkit-etask-stats, mỗi giờ :12) thu về
work/metrics/etask-stats/:
  YYYY-MM-DD.jsonl                     1 dòng/giờ: ingress từng API màn thống kê + đếm lỗi log + image
  raw/YYYY-MM-DD/HH-measure.jsonl.gz   dòng `MEASURE …` (MR !1998, khoá đã băm HMAC)
  raw/YYYY-MM-DD/HH-es_allocation.jsonl.gz  dòng `ES allocation: …` (có cả khi log đo tắt)
  deploys.jsonl                        mốc deploy/ghi chú (trước/sau)

Lệnh:
  python etask_stats_measure.py api      [--from D] [--to D] [--hours 8-17] [--all-days] [--top 25]
        # bảng theo API: req, TB ms, %>1 s, %>3 s, 5xx, trung vị p95 giờ + lỗi log (300k, too_many_buckets…)
  python etask_stats_measure.py compare  --before D1:D2 --after D3:D4 [--hours 8-17] [--all-days]
        # trước/sau theo API (số cộng được, bỏ giờ deploy)
  python etask_stats_measure.py measure  [--from D] [--to D]
        # từ dòng MEASURE: (a) X3 trùng khác pod, (b) trùng cùng pod, (c) W1' rating chồng workload, (d) U2 làm mới
        #   + credit-req served, alloc theo entry, credit-config
  python etask_stats_measure.py alloc    [--from D] [--to D] [--big 300] [--window 15]
        # từ dòng ES allocation (không cần log đo): took theo cỡ cây; lượt cây lớn cùng chữ ký khác pod ≤ window s
Mọi lệnh có --format md|json. Ngày theo giờ VN.
"""
import argparse
import datetime as dt
import glob
import gzip
import json
import os
import re
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
WORK = os.environ.get("WORK_DIR") or os.path.join(ROOT, "work")
BASE = os.path.join(WORK, "metrics", "etask-stats")
VN = dt.timezone(dt.timedelta(hours=7))
API_PREFIX = "/services/etask/api/"

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass


# ------------------------------------------------------------------ chung
def _days(d0, d1):
    a = dt.date.fromisoformat(d0)
    b = dt.date.fromisoformat(d1)
    while a <= b:
        yield a
        a += dt.timedelta(days=1)


def _default_range(args):
    today = dt.datetime.now(VN).date()
    d1 = args.date_to or today.isoformat()
    d0 = args.date_from or (dt.date.fromisoformat(d1) - dt.timedelta(days=1)).isoformat()
    return d0, d1


def _pctl(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round(q / 100 * (len(xs) - 1)))))
    return xs[k]


def _hours_set(spec):
    a, b = spec.split("-")
    return set(range(int(a), int(b) + 1))


def _load_hours(d0, d1):
    out = []
    for d in _days(d0, d1):
        f = os.path.join(BASE, d.isoformat() + ".jsonl")
        if os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                out += [json.loads(x) for x in fh if x.strip()]
    return out


def _deploy_hours():
    f = os.path.join(BASE, "deploys.jsonl")
    hs = set()
    if os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            for x in fh:
                if not x.strip():
                    continue
                r = json.loads(x)
                if str(r.get("note", "")).startswith("baseline: lần chụp đầu"):
                    continue
                t = dt.datetime.fromisoformat(r["at"]).astimezone(VN)
                hs.add(t.strftime("%Y-%m-%d %H:00"))
    return hs


def _deploy_marks():
    f = os.path.join(BASE, "deploys.jsonl")
    if not os.path.exists(f):
        return []
    with open(f, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


# ------------------------------------------------------------------ api (ingress)
def _select(hours, hset, all_days, skip_deploy=True):
    dep = _deploy_hours() if skip_deploy else set()
    keep, skipped = [], {"incomplete": 0, "deploy": 0, "weekend": 0, "other_hours": 0}
    for r in hours:
        t = dt.datetime.strptime(r["hour"], "%Y-%m-%d %H:%M")
        ing = r.get("ingress") or {}
        if t.hour not in hset:
            skipped["other_hours"] += 1
            continue
        if not all_days and t.weekday() >= 5:
            skipped["weekend"] += 1
            continue
        if "error" in ing or not ing.get("complete"):
            skipped["incomplete"] += 1
            continue
        if r["hour"] in dep:
            skipped["deploy"] += 1
            continue
        keep.append(r)
    return keep, skipped


def _short(path):
    return path[len(API_PREFIX):] if path.startswith(API_PREFIX) else path


def _agg_api(hours):
    acc = {}
    for r in hours:
        ing = r["ingress"]
        raw = ing.get("by_path_raw") or ing.get("by_path") or {}
        for path, v in (ing.get("by_path") or {}).items():
            a = acc.setdefault(path, {"req": 0, "sum_s": 0.0, "gt1": 0, "gt3": 0, "e5": 0, "max": 0.0, "p95h": []})
            b = v.get("bands") or {}
            a["req"] += v["requests"]
            a["sum_s"] += v.get("time_sum_s") or 0
            a["gt1"] += b.get("1_3", 0) + b.get("3_10", 0) + b.get("ge_10", 0)
            a["gt3"] += b.get("3_10", 0) + b.get("ge_10", 0)
            a["e5"] += v.get("5xx", 0)
            a["max"] = max(a["max"], v.get("max") or 0)
            # p95 giờ: lấy biến thể path nhiều request nhất (phân vị không gộp được)
            cands = [x for k, x in raw.items() if _norm_like(k) == path and x.get("p95") is not None]
            if v.get("p95") is not None:
                cands.append(v)
            if cands and v["requests"] >= 5:
                a["p95h"].append(max(cands, key=lambda x: x["requests"])["p95"])
    out = {}
    for p, a in acc.items():
        n = a["req"] or 1
        out[p] = {"requests": a["req"], "avg_ms": round(a["sum_s"] / n * 1000), "pct_gt1s": round(a["gt1"] / n * 100, 1),
                  "pct_gt3s": round(a["gt3"] / n * 100, 1), "5xx": a["e5"], "5xx_per_1k": round(a["e5"] / n * 1000, 1),
                  "p95_median_h": round(statistics.median(a["p95h"]), 2) if a["p95h"] else None, "max_s": round(a["max"], 1)}
    return out


_NORM = [(r"^/etask/services/", "/services/"), (r"/list-tasks?/[^/]+", "/list-task/{id}"),
         (r"/user/[^/]+/", "/user/{id}/"), (r"/project/[^/]+/", "/project/{id}/")]


def _norm_like(k):
    for pat, rep in _NORM:
        k = re.sub(pat, rep, k)
    return k


def _agg_logs(hours):
    keys = ("row_limit_300k", "too_many_buckets", "directory_cache_error", "es_allocation", "measure", "error")
    out = {k: 0 for k in keys}
    for r in hours:
        kinds = (r.get("app_logs") or {}).get("kinds") or {}
        for k in keys:
            out[k] += kinds.get(k, 0)
    return out


def cmd_api(args):
    d0, d1 = _default_range(args)
    hours, skipped = _select(_load_hours(d0, d1), _hours_set(args.hours), args.all_days)
    apis = _agg_api(hours)
    res = {"from": d0, "to": d1, "hours_used": len(hours), "skipped": skipped, "logs": _agg_logs(hours),
           "apis": dict(sorted(apis.items(), key=lambda kv: -kv[1]["requests"] * kv[1]["avg_ms"])[:args.top])}
    if args.format == "json":
        return res
    lines = [f"# Màn thống kê etask prod {d0} → {d1} (giờ {args.hours}{'' if args.all_days else ', T2–T6'})",
             f"Giờ dùng: {len(hours)} · bỏ: {skipped}",
             f"Log app (cộng các giờ dùng): {res['logs']}", "",
             "Xếp theo tổng thời gian (req × TB). p95 = trung vị các p95 theo giờ (giờ ≥ 5 req).", "",
             "| API | req | TB ms | % >1 s | % >3 s | 5xx | 5xx/1k | p95 giờ (s) | max s |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for p, v in res["apis"].items():
        lines.append(f"| {_short(p)} | {v['requests']} | {v['avg_ms']} | {v['pct_gt1s']} | {v['pct_gt3s']} | {v['5xx']} | "
                     f"{v['5xx_per_1k']} | {v['p95_median_h'] if v['p95_median_h'] is not None else '–'} | {v['max_s']} |")
    lines += ["", "Mốc deploy/ghi chú:"] + [f"- {m['at']} {m.get('image', '')} {m.get('note', '')}" for m in _deploy_marks()]
    return "\n".join(lines)


def cmd_compare(args):
    b0, b1 = args.before.split(":")
    a0, a1 = args.after.split(":")
    hs = _hours_set(args.hours)
    hb, sb = _select(_load_hours(b0, b1), hs, args.all_days)
    ha, sa = _select(_load_hours(a0, a1), hs, args.all_days)
    B, A = _agg_api(hb), _agg_api(ha)
    lb, la = _agg_logs(hb), _agg_logs(ha)
    nb, na = max(1, len(hb)), max(1, len(ha))
    rows = []
    for p in sorted(set(B) | set(A), key=lambda p: -(B.get(p, {}).get("requests", 0) * B.get(p, {}).get("avg_ms", 0))):
        rows.append({"api": p, "before": B.get(p), "after": A.get(p)})
    res = {"before": {"range": args.before, "hours": len(hb), "skipped": sb, "logs_per_hour": {k: round(v / nb, 2) for k, v in lb.items()}},
           "after": {"range": args.after, "hours": len(ha), "skipped": sa, "logs_per_hour": {k: round(v / na, 2) for k, v in la.items()}},
           "apis": rows}
    if args.format == "json":
        return res
    warn = []
    if len(hb) < 20 or len(ha) < 20:
        warn.append("⚠ ít giờ (< 20 giờ mỗi bên ≈ 2 ngày làm việc) — số dao động mạnh, chưa nên kết luận.")
    lines = [f"# So trước/sau — màn thống kê etask prod (giờ {args.hours})",
             f"Trước {args.before}: {len(hb)} giờ · Sau {args.after}: {len(ha)} giờ"] + warn + [
             f"Lỗi log / giờ — trước {res['before']['logs_per_hour']}", f"Lỗi log / giờ — sau {res['after']['logs_per_hour']}", "",
             "| API | req/giờ trước→sau | TB ms | % >1 s | % >3 s | 5xx/1k | p95 giờ (s) |", "|---|---|---|---|---|---|---|"]

    def f(v, k):
        return "–" if not v or v.get(k) is None else v[k]

    for r in rows[:args.top]:
        b, a = r["before"], r["after"]
        rq = f"{round((b or {}).get('requests', 0) / nb)}→{round((a or {}).get('requests', 0) / na)}"
        lines.append(f"| {_short(r['api'])} | {rq} | {f(b, 'avg_ms')}→{f(a, 'avg_ms')} | {f(b, 'pct_gt1s')}→{f(a, 'pct_gt1s')} | "
                     f"{f(b, 'pct_gt3s')}→{f(a, 'pct_gt3s')} | {f(b, '5xx_per_1k')}→{f(a, '5xx_per_1k')} | "
                     f"{f(b, 'p95_median_h')}→{f(a, 'p95_median_h')} |")
    return "\n".join(lines)


# ------------------------------------------------------------------ raw
def _raw(name, d0, d1):
    for d in _days(d0, d1):
        for f in sorted(glob.glob(os.path.join(BASE, "raw", d.isoformat(), f"*-{name}.jsonl.gz"))):
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                for x in fh:
                    if x.strip():
                        yield json.loads(x)


_KV = re.compile(r"(\w+)=(\S+)")


def _parse_measure(row):
    m = row["msg"]
    parts = m.split(" ", 2)
    if len(parts) < 2 or parts[0] != "MEASURE":
        return None
    ev = parts[1]
    kv = {}
    for k, v in _KV.findall(parts[2] if len(parts) > 2 else ""):
        kv.setdefault(k, v)  # ctx của alloc mang kind/load/key đứng trước — giữ lần đầu
    kv["_ev"], kv["_pod"], kv["_ts"] = ev, row["pod"], row["ts"]
    return kv


def _i(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _valid_key(k):
    return bool(k) and k.startswith("v1.")


def cmd_measure(args):
    d0, d1 = _default_range(args)
    ev = [x for x in (_parse_measure(r) for r in _raw("measure", d0, d1)) if x]
    by = {}
    for e in ev:
        by.setdefault(e["_ev"], []).append(e)
    res = {"from": d0, "to": d1, "lines": len(ev), "events": {k: len(v) for k, v in sorted(by.items())}}

    # credit-config
    res["credit_config"] = sorted({" ".join(f"{k}={v}" for k, v in e.items() if not k.startswith("_") and k not in ("ctx", "entry"))
                                   for e in by.get("credit-config", [])})

    # credit-req: served theo kind
    req = by.get("credit-req", [])
    served = {}
    for e in req:
        s = served.setdefault(e.get("kind", "?"), {})
        s[e.get("served", "?")] = s.get(e.get("served", "?"), 0) + 1
    ms = {}
    for e in req:
        ms.setdefault((e.get("kind"), e.get("served")), []).append(_i(e.get("ms"), 0))
    res["credit_req"] = {"served": served,
                         "ms": {f"{k}/{s}": {"n": len(v), "p50": _pctl(v, 50), "p95": _pctl(v, 95), "max": max(v)}
                                for (k, s), v in sorted(ms.items(), key=lambda kv: str(kv[0]))}}
    res["keys_unusable"] = sum(1 for e in req if not _valid_key(e.get("key")))

    # alloc theo load (ES ms của một lượt tính) + theo entry
    alloc = by.get("alloc", [])
    es_ms_by_load = {}
    ent = {}
    for e in alloc:
        m = _i(e.get("ms"), 0)
        if e.get("load"):
            es_ms_by_load[e["load"]] = es_ms_by_load.get(e["load"], 0) + m
        x = ent.setdefault(e.get("entry", "-"), {"n": 0, "err": 0, "ms": [], "big": 0})
        x["n"] += 1
        x["err"] += e.get("outcome") != "ok"
        x["ms"].append(m)
        x["big"] += (_i(e.get("slot"), 0) >= args.big)
    res["alloc_by_entry"] = {k: {"n": v["n"], "errors": v["err"], "big_tree": v["big"], "ms_p50": _pctl(v["ms"], 50),
                                 "ms_p95": _pctl(v["ms"], 95), "ms_sum_s": round(sum(v["ms"]) / 1000, 1)}
                             for k, v in sorted(ent.items(), key=lambda kv: -sum(kv[1]["ms"]))}

    # lượt tính (credit-cache) có đủ mốc
    loads = []
    for e in by.get("credit-cache", []):
        st = _i(e.get("startEpochMs"))
        m = _i(e.get("ms"))
        if st is None or m is None:
            continue
        loads.append({"kind": e.get("kind"), "load": e.get("load"), "key": e.get("key"), "pair": e.get("pair"),
                      "trigger": e.get("trigger"), "pod": e["_pod"], "start": st, "end": st + m, "ms": m,
                      "ok": e.get("outcome") == "ok", "exp": _i(e.get("expiresAtEpochMs")),
                      "dbe": e.get("doneBeforeExpiry"), "es_ms": es_ms_by_load.get(e.get("load"), 0)})
    total_ms = sum(x["ms"] for x in loads)
    total_es = sum(x["es_ms"] for x in loads)

    # (a) X3 / (b) cùng pod: lượt sau cùng key bắt đầu trước hạn của lượt ok trước đó
    xs = {"diff_pod": {"n": 0, "ms": 0, "es_ms": 0}, "same_pod": {}}
    groups = {}
    for x in loads:
        if _valid_key(x["key"]):
            groups.setdefault(x["key"], []).append(x)
    for g in groups.values():
        g.sort(key=lambda x: x["start"])
        for i, cur in enumerate(g):
            prev_ok = [p for p in g[:i] if p["ok"] and p["exp"] and cur["start"] < p["exp"]]
            if not prev_ok:
                continue
            if any(p["pod"] != cur["pod"] for p in prev_ok) and not any(p["pod"] == cur["pod"] for p in prev_ok):
                xs["diff_pod"]["n"] += 1
                xs["diff_pod"]["ms"] += cur["ms"]
                xs["diff_pod"]["es_ms"] += cur["es_ms"]
            else:
                t = cur["trigger"] or "?"
                s = xs["same_pod"].setdefault(t, {"n": 0, "ms": 0})
                s["n"] += 1
                s["ms"] += cur["ms"]
    res["x3_cross_pod"] = {"loads": len(loads), "loads_ms_sum_s": round(total_ms / 1000, 1),
                           "loads_es_ms_sum_s": round(total_es / 1000, 1),
                           "dup_loads": xs["diff_pod"]["n"], "dup_ms_s": round(xs["diff_pod"]["ms"] / 1000, 1),
                           "dup_es_ms_s": round(xs["diff_pod"]["es_ms"] / 1000, 1),
                           "dup_share_es_pct": round(xs["diff_pod"]["es_ms"] / total_es * 100, 1) if total_es else None}
    res["same_pod_repeat_by_trigger"] = xs["same_pod"]

    # (c) W1': rating tự tính, bắt đầu trong khoảng chạy của một workload cùng pair
    wl = {}
    for x in loads:
        if x["kind"] == "workload" and _valid_key(x["pair"]):
            wl.setdefault(x["pair"], []).append(x)
    w = {"rating_computed": 0, "overlap_same_pod": 0, "overlap_diff_pod": 0, "no_overlap": 0, "no_data": 0}
    for e in req:
        if e.get("kind") != "rating" or not str(e.get("served", "")).startswith("computed"):
            continue
        w["rating_computed"] += 1
        st = _i(e.get("startEpochMs"))
        if st is None or not _valid_key(e.get("pair")):
            w["no_data"] += 1
            continue
        hits = [x for x in wl.get(e["pair"], []) if x["start"] <= st <= x["end"]]
        if not hits:
            w["no_overlap"] += 1
        elif any(x["pod"] == e["_pod"] for x in hits):
            w["overlap_same_pod"] += 1
        else:
            w["overlap_diff_pod"] += 1
    res["w1_rating_overlaps_workload"] = w

    # (d) U2: lượt làm mới nền có xong trước hạn bản cũ không + từ chối
    u = {"refresh_loads": 0, "true": 0, "false": 0, "unknown": 0}
    for x in loads:
        if x["trigger"] == "refresh":
            u["refresh_loads"] += 1
            u[x["dbe"] if x["dbe"] in ("true", "false") else "unknown"] += 1
    rej = {}
    for e in by.get("credit-refresh", []):
        rej[e.get("taskKind", "?")] = rej.get(e.get("taskKind", "?"), 0) + 1
    u["rejected_by_taskKind"] = rej
    res["u2_refresh"] = u

    if args.format == "json":
        return res
    L = [f"# MEASURE màn thống kê etask prod {d0} → {d1}", f"Dòng: {res['lines']} · theo event: {res['events']}",
         f"credit-config: {res['credit_config'] or '–'}",
         f"Khoá không dùng được (nosecret/na): {res['keys_unusable']}", "",
         "## credit-req (mẫu số mọi tỷ lệ)", f"served: {served}"]
    L += [f"- {k}: n={v['n']} p50={v['p50']} p95={v['p95']} max={v['max']} ms" for k, v in res["credit_req"]["ms"].items()]
    a = res["x3_cross_pod"]
    L += ["", "## (a) X3 — lượt tính trùng KHÁC pod (bắt đầu trước hạn của lượt ok cùng khoá ở pod khác)",
          f"lượt tính {a['loads']} · tổng {a['loads_ms_sum_s']} s · ES {a['loads_es_ms_sum_s']} s",
          f"trùng khác pod: {a['dup_loads']} lượt · {a['dup_ms_s']} s · ES {a['dup_es_ms_s']} s "
          f"(= {a['dup_share_es_pct']}% thời gian ES)",
          "", "## (b) lặp cùng pod theo trigger", f"{res['same_pod_repeat_by_trigger'] or '–'}",
          "", "## (c) W1' — rating tự tính chồng lên workload cùng pair", f"{w}",
          "", "## (d) U2 — làm mới nền", f"{u}",
          "", "## alloc theo entry (ES)", "| entry | n | lỗi | cây lớn | p50 ms | p95 ms | tổng s |", "|---|---:|---:|---:|---:|---:|---:|"]
    L += [f"| {k} | {v['n']} | {v['errors']} | {v['big_tree']} | {v['ms_p50']} | {v['ms_p95']} | {v['ms_sum_s']} |"
          for k, v in res["alloc_by_entry"].items()]
    return "\n".join(L)


# ------------------------------------------------------------------ ES allocation (không cần log đo)
_ALLOC = re.compile(r"ES allocation: (\d+) slot \+ (\d+) người qua agg trực tiếp \((\d+) phần\) x (\d+) agg, took=(-?\d+) ms")


def cmd_alloc(args):
    d0, d1 = _default_range(args)
    rows = []
    for r in _raw("es_allocation", d0, d1):
        m = _ALLOC.search(r["msg"])
        if not m:
            continue
        slot, direct, parts, aggs, took = map(int, m.groups())
        t = dt.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
        rows.append({"t": t, "pod": r["pod"], "slot": slot, "direct": direct, "parts": parts, "aggs": aggs, "took": took})
    rows.sort(key=lambda x: x["t"])
    big = [x for x in rows if x["slot"] >= args.big]
    took = [x["took"] for x in rows if x["took"] >= 0]
    tb = [x["took"] for x in big if x["took"] >= 0]
    # Chữ ký thô (slot, direct, parts, aggs) — KHÔNG phải khoá thật (P0A: chỉ là chỉ dấu, có thể trùng ngẫu nhiên)
    dup = {"n": 0, "took_s": 0.0}
    last = {}
    for x in big:
        sig = (x["slot"], x["direct"], x["parts"], x["aggs"])
        for prev in last.get(sig, []):
            if prev["pod"] != x["pod"] and x["t"] - prev["t"] <= args.window:
                dup["n"] += 1
                dup["took_s"] += max(0, x["took"]) / 1000
                break
        last.setdefault(sig, []).append(x)
        last[sig] = [p for p in last[sig] if x["t"] - p["t"] <= args.window]
    by_aggs = {}
    for x in rows:
        by_aggs.setdefault(x["aggs"], []).append(max(0, x["took"]))
    res = {"from": d0, "to": d1, "lines": len(rows), "took_p50": _pctl(took, 50), "took_p95": _pctl(took, 95),
           "took_p99": _pctl(took, 99), "took_max": max(took) if took else None, "ge_1s": sum(1 for t in took if t >= 1000),
           "big_tree": {"n": len(big), "took_p50": _pctl(tb, 50), "took_p95": _pctl(tb, 95), "took_sum_s": round(sum(tb) / 1000, 1)},
           "big_same_signature_other_pod_within_window": {"n": dup["n"], "took_s": round(dup["took_s"], 1),
                                                          "share_pct": round(dup["took_s"] / (sum(tb) / 1000) * 100, 1) if tb else None},
           "by_aggs": {k: {"n": len(v), "took_sum_s": round(sum(v) / 1000, 1), "p95": _pctl(v, 95)} for k, v in sorted(by_aggs.items())}}
    if args.format == "json":
        return res
    return "\n".join([
        f"# ES allocation etask prod {d0} → {d1} (cây lớn = slot ≥ {args.big})",
        f"dòng {res['lines']} · took p50 {res['took_p50']} p95 {res['took_p95']} p99 {res['took_p99']} max {res['took_max']} ms · ≥1 s: {res['ge_1s']}",
        f"cây lớn: {res['big_tree']}",
        f"cùng chữ ký khác pod ≤ {args.window} s (chỉ dấu X3, KHÔNG phải bằng chứng — xem MEASURE (a)): "
        f"{res['big_same_signature_other_pod_within_window']}",
        f"theo số agg (8≈workload, 3≈rating — suy luận): {res['by_aggs']}"])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, rng=True):
        if rng:
            p.add_argument("--from", dest="date_from")
            p.add_argument("--to", dest="date_to")
        p.add_argument("--format", choices=["md", "json"], default="md")

    a = sub.add_parser("api")
    common(a)
    a.add_argument("--hours", default="8-17")
    a.add_argument("--all-days", action="store_true")
    a.add_argument("--top", type=int, default=25)
    c = sub.add_parser("compare")
    common(c, rng=False)
    c.add_argument("--before", required=True)
    c.add_argument("--after", required=True)
    c.add_argument("--hours", default="8-17")
    c.add_argument("--all-days", action="store_true")
    c.add_argument("--top", type=int, default=25)
    m = sub.add_parser("measure")
    common(m)
    m.add_argument("--big", type=int, default=300)
    al = sub.add_parser("alloc")
    common(al)
    al.add_argument("--big", type=int, default=300)
    al.add_argument("--window", type=int, default=15)
    args = ap.parse_args()
    out = {"api": cmd_api, "compare": cmd_compare, "measure": cmd_measure, "alloc": cmd_alloc}[args.cmd](args)
    print(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
