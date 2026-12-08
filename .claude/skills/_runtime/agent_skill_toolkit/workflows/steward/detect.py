"""Group ④ detection (docs/design/repo-steward.md §5, S1): plain rules over the hourly prod snapshots.

No LLM, no network: reads `work/metrics/<service>/<date>.jsonl` (written by prod_snapshot.py every hour)
and compares the latest hours with a BASELINE = the same hour on earlier days of the same day type
(weekday vs weekend). What crosses a rule becomes a detection; `apply` turns detections into ledger items
with a STABLE fingerprint (no hour in it), so the same problem seen again raises seen_count / reopens a
closed item instead of piling up duplicates.

Rules (each needs enough traffic + a baseline, else it stays silent — no baseline is not an alarm):
  collector   the snapshot section errored N hours in a row      -> toolkit item (we are blind)
  stale       no snapshot for >= STALE_H hours                    -> toolkit item
  5xx         5xx rate well above baseline, >= 2 of the last 3 h  -> S2 (S1 above 5 %)
  p95         overall p95 well above baseline, >= 2 of last 3 h   -> S2
  path        one API's p95 well above its baseline (latest hour) -> S3
  log_new     an error kind that is ~0 in the baseline appears    -> S2
  log_spike   an error kind far above its baseline                -> S3
  pods        pods not ready / restarts went up                   -> S2
  kafka_lag   consumer lag high and growing                       -> S2
etask-capacity (etask_capacity.py rows, absolute SLO thresholds — no baseline, PLAN etask ×100 G0-M11;
OFF unless PROD_DETECT_CAPACITY=on in the environment or .env — the hourly timer runs with --apply):
  slo_api     routes missing p95 < 200 ms (THƯỜNG) / < 1 s (NẶNG) in the latest hour -> S3, one item per class
  tx_slots    etask_global avg concurrent transactions > 50 % of the pool (80)      -> S2
  reflag      sync_reference_tables lag > 60 s (or a stream not Running)            -> S2 (S1 > 600 s)
  outbox_age  oldest PENDING outbox row > 60 s                                      -> S2
Every evidence line names the last deploy within 24 h (deploys.jsonl), when there is one.
"""

import datetime as dt
import glob
import json
import os
import sqlite3
import statistics
import time

from agent_skill_toolkit.core import env, paths

from . import capacity as C
from . import ledger as L

VN = dt.timezone(dt.timedelta(hours=7))
STALE_H = 3
BLIND_H = 3
BASELINE_DAYS = 10
MIN_BASE = 2
MIN_REQ = 200
MIN_PATH_REQ = 50
# informational log kinds (counters, not problems)
IGNORE_KINDS = {"warn", "kafka_consumed", "push_sent", "push_attempt", "push_no_device", "es_allocation"}
IGNORE_PREFIXES = ("measure",)
SERVICE_PROJECT = {"etask-stats": "etask", "etask-capacity": "etask"}
CAPACITY_SERVICES = {"etask-capacity"}       # rows keyed by taken_at (etask_capacity.py), checked by check_capacity
TX_SLOT_LIMIT = 0.5 * C.TX_CAP_DEFAULT
REFLAG_S, REFLAG_S1_S = 60, 600
OUTBOX_AGE_S = 60
CAPACITY_CORE = ("api", "tablet", "reflag", "outbox")
LIVE_H = 1.5              # capacity rows older than this are history (collector :17, detector :25)
# catch-all kinds ("any ERROR line"): a handful at a quiet hour is normal — "new" needs real volume
GENERIC_KINDS = {"error"}
NEW_MIN, NEW_MIN_GENERIC = 5, 50


def metrics_dir() -> str:
    return os.path.join(paths.work_dir(), "metrics")


def services(folder: str = "") -> list:
    d = folder or metrics_dir()
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(d, "*"))
                  if os.path.isdir(p) and glob.glob(os.path.join(p, "*.jsonl")) and os.path.basename(p) != "toolkit")


def _hour(rec) -> dt.datetime:
    return dt.datetime.strptime(rec["hour"], "%Y-%m-%d %H:%M").replace(tzinfo=VN)


def load(service: str, folder: str = "", days: int = BASELINE_DAYS + 2, now: dt.datetime = None) -> list:
    d = os.path.join(folder or metrics_dir(), service)
    now = now or dt.datetime.now(VN)
    out = []
    for i in range(days, -1, -1):
        f = os.path.join(d, (now - dt.timedelta(days=i)).strftime("%Y-%m-%d") + ".jsonl")
        if not os.path.isfile(f):
            continue
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    _hour(r)
                except (ValueError, KeyError, TypeError):
                    continue
                out.append(r)
    out.sort(key=lambda r: r["hour"])
    return out


def deploys(service: str, folder: str = "") -> list:
    f = os.path.join(folder or metrics_dir(), service, "deploys.jsonl")
    if not os.path.isfile(f):
        return []
    out = []
    with open(f, encoding="utf-8") as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _ok(sec) -> bool:
    return isinstance(sec, dict) and "error" not in sec


def _weekend(h: dt.datetime) -> bool:
    return h.weekday() >= 5


def baseline(recs: list, at: dt.datetime, sec: str = "ingress") -> list:
    """Earlier records of the same hour-of-day and day type with `sec` usable; too few of the same day type
    (a weekend after a short history) -> every earlier day at that hour (weekday traffic is the stricter one:
    a weekend compared with weekdays rarely looks WORSE by accident)."""
    same = [r for r in recs if _hour(r).hour == at.hour and _hour(r).date() < at.date() and _ok(r.get(sec))
            and (at - _hour(r)).days <= BASELINE_DAYS]
    typed = [r for r in same if _weekend(_hour(r)) == _weekend(at)]
    return typed if len(typed) >= MIN_BASE else same


def _med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _rate5(ing) -> float:
    n = ing.get("requests") or 0
    return (ing.get("5xx") or 0) / n if n else 0.0


def _recent_deploy(dps: list, at: dt.datetime) -> str:
    for d in reversed(dps):
        try:
            t = dt.datetime.fromisoformat(d["at"])
        except (KeyError, ValueError):
            continue
        if dt.timedelta(0) <= at + dt.timedelta(hours=1) - t <= dt.timedelta(hours=24):
            return f" · deploy gần nhất {d.get('image')} lúc {t.strftime('%d/%m %H:%M')}"
    return ""


def _why(lt) -> str:
    """kube last_terminated: a dict {reason, exitCode, ...} or already a string."""
    if isinstance(lt, dict):
        return f"{lt.get('reason', '')} {lt.get('exitCode', lt.get('exit_code', ''))}".strip()
    return str(lt or "")


def _det(service, project, rule, key, severity, title, evidence, env="prod"):
    return {"service": service, "project": project, "rule": rule, "severity": severity, "env": env,
            "fingerprint": f"detect:{service}:{rule}" + (f":{key}" if key else ""), "title": title,
            "evidence": evidence}


def top_paths(rec: dict, base: list, n: int = 5) -> str:
    """The APIs that pushed the hour's p95 up: ranked by (p95 - baseline p95) x requests, so a busy API that
    got slower beats a rare one that is always slow. Evidence for whoever must find the cause in code."""
    rows = []
    for path, cur in ((rec.get("ingress") or {}).get("by_path_raw") or {}).items():
        req, p = cur.get("requests") or 0, cur.get("p95")
        if req < 10 or not p:
            continue
        olds = [((b["ingress"].get("by_path_raw") or {}).get(path) or {}).get("p95") for b in base]
        bp = _med([o for o in olds if o])
        rows.append(((p - (bp or 0)) * req, path, p, bp, req))
    rows = sorted((r for r in rows if r[0] > 0), reverse=True)[:n]
    return "; ".join(f"{path} p95 {p:.2f} s (nền {'%.2f s' % bp if bp else 'mới'}, {req} req)"
                     for _, path, p, bp, req in rows)


def check_service(service: str, recs: list, dps: list = None, now: dt.datetime = None) -> dict:
    now = now or dt.datetime.now(VN)
    project = SERVICE_PROJECT.get(service, service)
    dps = dps or []
    out, notes = [], []
    if not recs:
        return {"service": service, "detections": [], "notes": ["no snapshots"]}
    last = recs[-1]
    lh = _hour(last)
    age_h = (now - lh).total_seconds() / 3600
    if age_h >= STALE_H + 1:                                   # the record of hour H is written at H+1:07
        out.append(_det(service, "toolkit", "stale", "", "S2", f"Bộ thu số {service} ngừng ghi",
                        f"bản ghi cuối {last['hour']} ({age_h:.0f} giờ trước) — timer prod_snapshot có chạy không?"))
    for sec in ("ingress", "app_logs", "kube", "kafka", "db"):
        tail = [r for r in recs[-BLIND_H:] if sec in r]
        if len(tail) == BLIND_H and all(not _ok(r[sec]) for r in tail):
            out.append(_det(service, "toolkit", "collector", sec, "S2", f"Bộ thu số {service}/{sec} mù",
                            f"{BLIND_H} giờ liền lỗi tới {tail[-1]['hour']}: {str(tail[-1][sec].get('error'))[:200]}"))
    dep = _recent_deploy(dps, lh)

    # --- ingress: 5xx + p95 must hold in >= 2 of the last 3 usable hours (one bad hour is noise)
    hits5, hitsp, ev5, evp, top5 = 0, 0, "", "", 0.0
    for r in [r for r in recs[-3:] if _ok(r.get("ingress"))]:
        ing, base = r["ingress"], baseline(recs, _hour(r))
        if (ing.get("requests") or 0) < MIN_REQ or len(base) < MIN_BASE:
            continue
        b5 = _med([_rate5(b["ingress"]) for b in base]) or 0.0
        r5 = _rate5(ing)
        if (ing.get("5xx") or 0) >= 10 and r5 > max(3 * b5, 0.005):
            hits5 += 1
            top5 = max(top5, r5)
            ev5 = f"{r['hour']}: 5xx {ing.get('5xx')}/{ing.get('requests')} = {r5:.2%} (nền {b5:.2%})"
        bp = _med([b["ingress"].get("p95") for b in base])
        p = ing.get("p95")
        if bp and p and p > max(1.5 * bp, bp + 0.5):
            hitsp += 1
            evp = f"{r['hour']}: p95 {p:.2f} s (nền {bp:.2f} s, {len(base)} ngày cùng giờ)"
            tp = top_paths(r, base)
            if tp:
                evp += f" · API kéo lên: {tp}"
    if hits5 >= 2:
        sev = "S1" if top5 > 0.05 else "S2"
        out.append(_det(service, project, "5xx", "", sev, f"{service} prod: tỷ lệ 5xx tăng", ev5 + dep))
    if hitsp >= 2:
        out.append(_det(service, project, "p95", "", "S2", f"{service} prod: p95 tăng", evp + dep))

    # --- per API (latest usable hour only)
    lr = next((r for r in reversed(recs[-2:]) if _ok(r.get("ingress"))), None)
    if lr:
        base = baseline(recs, _hour(lr))
        bp_raw = lr["ingress"].get("by_path_raw") or {}
        for path, cur in bp_raw.items():
            olds = [((b["ingress"].get("by_path_raw") or {}).get(path) or {}).get("p95") for b in base]
            olds = [o for o in olds if o]
            if (cur.get("requests") or 0) < MIN_PATH_REQ or len(olds) < MIN_BASE or not cur.get("p95"):
                continue
            bp = _med(olds)
            if cur["p95"] >= 1.0 and cur["p95"] > max(2 * bp, bp + 1.0):
                out.append(_det(service, project, "path", path, "S3", f"{service} prod: API chậm {path}"[:300],
                                f"{lr['hour']}: p95 {cur['p95']:.2f} s, {cur['requests']} req (nền {bp:.2f} s){dep}"))

    # --- app log kinds (latest usable hour)
    la = next((r for r in reversed(recs[-2:]) if _ok(r.get("app_logs"))), None)
    if la:
        at = _hour(la)
        base = baseline(recs, at, "app_logs")
        if len(base) >= MIN_BASE:
            for kind, n in (la["app_logs"].get("kinds") or {}).items():
                if kind in IGNORE_KINDS or kind.startswith(IGNORE_PREFIXES) or not isinstance(n, int):
                    continue
                olds = [(r["app_logs"].get("kinds") or {}).get(kind, 0) or 0 for r in base]
                b = _med(olds) or 0
                if max(olds) < 1 and n >= (NEW_MIN_GENERIC if kind in GENERIC_KINDS else NEW_MIN):                   # never seen at this hour on any baseline day
                    out.append(_det(service, project, "log_new", kind, "S2", f"{service} prod: log lỗi mới '{kind}'",
                                    f"{la['hour']}: {n} dòng, nền cùng giờ ≈ 0{dep}"))
                elif b >= 1 and n >= 20 and n > 3 * b:
                    out.append(_det(service, project, "log_spike", kind, "S3", f"{service} prod: log '{kind}' tăng vọt",
                                    f"{la['hour']}: {n} dòng (nền {b:.0f}){dep}"))
        else:
            notes.append(f"app_logs: chưa đủ nền cùng giờ ({len(base)} ngày)")

    # --- pods (live state, last two records)
    kr = [r for r in recs[-2:] if _ok(r.get("kube"))]
    if kr:
        k = kr[-1]["kube"]
        if k.get("replicas") and (k.get("ready") or 0) < k["replicas"]:
            out.append(_det(service, project, "pods", "ready", "S2", f"{service} prod: pod chưa sẵn sàng",
                            f"{kr[-1]['hour']}: ready {k.get('ready')}/{k['replicas']} (image {k.get('image')})"))
        if len(kr) == 2:
            before = {p["name"]: p.get("restarts") or 0 for p in kr[0]["kube"].get("pods") or []}
            up = [(p["name"], (p.get("restarts") or 0) - before[p["name"]]) for p in k.get("pods") or []
                  if p["name"] in before and (p.get("restarts") or 0) > before[p["name"]]]
            if up:
                out.append(_det(service, project, "pods", "restart", "S2", f"{service} prod: pod restart",
                                f"{kr[-1]['hour']}: " + ", ".join(f"{n} +{d}" for n, d in up) +
                                " — " + ", ".join(_why(p.get("last_terminated"))
                                                  for p in k.get("pods") or [] if p["name"] in dict(up))))

    # --- kafka lag high AND growing over the last 3 records
    kf = [r for r in recs[-3:] if _ok(r.get("kafka"))]
    if len(kf) == 3:
        for t in kf[-1]["kafka"].get("topics") or []:
            series = [next((x.get("lag_total") for x in r["kafka"].get("topics") or []
                            if x.get("topic") == t.get("topic") and x.get("group") == t.get("group")), None) for r in kf]
            if None not in series and series[-1] >= 1000 and series[0] < series[1] < series[2]:
                out.append(_det(service, project, "kafka_lag", f"{t['topic']}/{t['group']}", "S2",
                                f"{service} prod: Kafka lag tăng {t['topic']}",
                                f"lag {' → '.join(map(str, series))} ({kf[0]['hour']} → {kf[-1]['hour']})"))
    return {"service": service, "last_hour": last["hour"], "detections": out, "notes": notes}


def check_capacity(service: str, rows: list, dps: list = None, now: dt.datetime = None) -> dict:
    """Absolute SLO rules over etask_capacity rows (sorted by taken_at)."""
    now = now or dt.datetime.now(VN)
    project = SERVICE_PROJECT.get(service, service)
    out = []
    if not rows:
        return {"service": service, "detections": [], "notes": ["no snapshots"]}
    last = rows[-1]
    lt = C.ts(last)
    # a scheduled run writes every section; `run --only x` rows must not hide a stopped timer
    full = [r for r in rows if all(k in r for k in CAPACITY_CORE)]
    ref = full[-1] if full else last
    age_h = (now - C.ts(ref)).total_seconds() / 3600
    if age_h >= STALE_H + 1:
        out.append(_det(service, "toolkit", "stale", "", "S2", f"Bộ thu số {service} ngừng ghi",
                        f"lần thu đủ cuối {ref['taken_at']} ({age_h:.0f} giờ trước) — timer agentkit-etask-capacity có chạy không?"))
    for sec in CAPACITY_CORE + ("db", "kafka", "pods"):
        tail = [r for r in rows if sec in r][-BLIND_H:]
        if len(tail) == BLIND_H and all(not _ok(r[sec]) for r in tail):
            out.append(_det(service, "toolkit", "collector", sec, "S2", f"Bộ thu số {service}/{sec} mù",
                            f"{BLIND_H} lần liền lỗi tới {tail[-1]['taken_at']}: {str(tail[-1][sec].get('error'))[:200]}"))
    dep = _recent_deploy(dps or [], lt.replace(minute=0, second=0, microsecond=0))
    missing = []

    def live(sec, n=1):
        """The newest n rows carrying `sec`, only if all are usable, the newest is not older than the newest
        full run and is fresh (live state): never fall back to an older value when the latest collection of
        that section failed or was skipped."""
        have = [r for r in rows if sec in r][-n:]
        if len(have) == n and all(_ok(r[sec]) for r in have) and C.ts(have[-1]) >= C.ts(ref) and \
                (now - C.ts(have[-1])).total_seconds() <= LIVE_H * 3600:
            return have
        missing.append(sec)
        return None

    # --- API SLO: newest API section; a route is judged from SLO_MIN_REQ requests in the hour
    la = live("api")
    la = la[0] if la else None
    if la:
        miss = C.slo_api(la["api"])
        for cls, label, edge in (("normal", "THƯỜNG", "200 ms"), ("heavy", "NẶNG", "1 s")):
            bad = miss[cls]
            if not bad:
                continue
            judged = C.judged_routes(la["api"], cls == "heavy")
            top = "; ".join(f"{k} {share:.0%} <{edge} ({n} req)" for k, n, share, _ in bad[:5])
            out.append(_det(service, project, "slo_api", cls, "S3",
                            f"etask prod: {len(bad)}/{judged} route {label} vượt SLO p95 {edge}",
                            f"{la['api'].get('from', '')[11:16]}–{la['api'].get('to', '')[11:16]}: {top}{dep}"))

    # --- transaction slots on etask_global (FoundRowsPool = the real tx pool)
    pair = live("tablet", 2)
    tb = C.tx_busy(*pair) if pair else None
    if pair and not tb:
        missing.append("tablet")                  # gap or tablet restart between the two rows
    if tb:
        busy, cap, waits = tb
        if busy > TX_SLOT_LIMIT:                  # absolute: 50 % of the agreed 80, whatever the pool reports
            inuse = pair[1]["tablet"].get("FoundRowsPoolInUse")
            out.append(_det(service, project, "tx_slots", "etask_global", "S2",
                            "etask prod: slot transaction etask_global vượt 50% trần",
                            f"{pair[0]['taken_at'][11:16]}–{pair[1]['taken_at'][11:16]}: TB {busy:.1f} slot (ngưỡng {TX_SLOT_LIMIT:.0f}, trần pool {cap}), "
                            f"InUse lúc đo {inuse}, chờ pool +{waits}{dep}"))

    # --- reference tables replication lag
    rr = live("reflag")
    rr = rr[0] if rr else None
    if rr:
        f = rr["reflag"]
        mx, stopped = f.get("max_s") or 0, f.get("not_running") or 0
        if mx > REFLAG_S or stopped:
            worst = ", ".join(f"{s}:{v}s" for s, v in (f.get("worst") or [])[:5])
            out.append(_det(service, project, "reflag", "sync_reference_tables", "S1" if mx > REFLAG_S1_S else "S2",
                            "etask prod: reference lag sync_reference_tables vượt 60 s",
                            f"{rr['taken_at'][11:16]}: max {mx} s, {f.get('over_60s', 0)}/{f.get('streams')} stream > 60 s, "
                            f"{stopped} không Running · tệ nhất {worst}{dep}"))

    # --- outbox: oldest PENDING row
    ro = live("outbox")
    ro = ro[0] if ro else None
    if ro:
        pend = (ro["outbox"].get("by_status") or {}).get("PENDING") or {}
        if (pend.get("oldest_s") or 0) > OUTBOX_AGE_S:
            out.append(_det(service, project, "outbox_age", "PENDING", "S2",
                            "etask prod: outbox PENDING kẹt quá 60 s",
                            f"{ro['taken_at'][11:16]}: dòng cũ nhất {pend.get('oldest_s')} s, PENDING {pend.get('n')}{dep}"))
    notes = [f"không có số sống cho: {', '.join(sorted(set(missing)))}"] if missing else []
    # blind = some rule could not look this run -> recovered() must not read the silence as "fixed"
    return {"service": service, "last_hour": last["taken_at"][:16].replace("T", " "), "detections": out,
            "notes": notes, "blind": bool(missing)}


def capacity_enabled() -> bool:
    return (env.get("PROD_DETECT_CAPACITY") or "").strip().lower() in ("1", "on", "true", "yes")


def run(folder: str = "", only: list = None, now: dt.datetime = None) -> list:
    out = []
    for s in services(folder):
        if only and s not in only:
            continue
        if s in CAPACITY_SERVICES:
            if not capacity_enabled():
                out.append({"service": s, "detections": [], "notes": ["tắt (PROD_DETECT_CAPACITY=on để bật)"]})
                continue
            dps = deploys(s, folder) or deploys("etask-stats", folder)
            out.append(check_capacity(s, C.load_rows(os.path.join(folder or metrics_dir(), s)), dps, now=now))
        else:
            out.append(check_service(s, load(s, folder, now=now), deploys(s, folder), now=now))
    return out


def apply(results: list, path: str = "") -> list:
    out = []
    for res in results:
        for d in res["detections"]:
            op = L.new_op("add", "agent:prod_detect", project=d["project"], kind="issue", severity=d["severity"],
                          env=d["env"], title=d["title"], fingerprint=d["fingerprint"], source="detect",
                          evidence=d["evidence"])
            out.append({"fingerprint": d["fingerprint"], "severity": d["severity"], **L.submit(op, path)})
    return out


ROOT_WINDOW_H = 2


def propose_roots(applied: list, path: str = "", window_h: float = ROOT_WINDOW_H) -> list:
    """A NEW detect item that appeared within ±window_h of another open item of the same project + service
    (a deploy, a DB stall usually shows as p95 + slow APIs + a log spike at once) -> an UNCONFIRMED same_root
    link to the oldest of them. Only a human confirms (then they share one budget, §4.0)."""
    new = [a for a in applied if a.get("created") and a.get("id")]
    if not new:
        return []
    out = []
    with L.Ledger(path, read_only=True) as lg:
        pairs = []
        for a in new:
            it = lg.get(a["id"])
            svc = (it.get("fingerprint") or "").split(":")[1:2]
            if not svc:
                continue
            near = [o for o in lg.list(project=it["project"], status=L.OPEN, limit=1000)
                    if o["id"] != it["id"] and o.get("source") == "detect"
                    and (o.get("fingerprint") or "").split(":")[1:2] == svc
                    and abs(float(o["created"]) - float(it["created"])) <= window_h * 3600]
            if near:
                root = min(near, key=lambda o: o["created"])
                if not any(l["rel"] == "same_root" for l in lg.links(it["id"])):
                    pairs.append((root["id"], it["id"]))
    for a, b in pairs:
        out.append(L.submit(L.new_op("link", "agent:prod_detect", a=a, b=b, rel="same_root"), path))
    return out


RECOVER_H = 6
RECOVER_TAG = "[tự hồi]"


def recovered(results: list, path: str = "", now: float = None, quiet_h: float = RECOVER_H) -> list:
    """Open detect items that stopped firing: the service's collector is healthy this run, the item's
    fingerprint is not among this run's detections, and it was last seen >= quiet_h ago -> ONE note proposing
    to close it (a human closes; recovery after a blind collector proves nothing, so blind services are
    skipped). A later sighting moves last_seen, so a new recovery is noted again."""
    now = float(now or time.time())
    healthy, firing = set(), set()
    for r in results:
        rules = {d["rule"] for d in r.get("detections", [])}
        firing |= {d["fingerprint"] for d in r.get("detections", [])}
        if r.get("last_hour") and not r.get("blind") and not rules & {"collector", "stale"}:
            healthy.add(r["service"])
    out = []
    try:
        lg = L.Ledger(path, read_only=True)
    except FileNotFoundError:
        return out
    try:
        todo = []
        for it in lg.list(status=L.OPEN, limit=1000):
            fp = it.get("fingerprint") or ""
            if it.get("source") != "detect" or not fp.startswith("detect:") or fp in firing:
                continue
            if fp.split(":")[1] not in healthy or now - float(it["last_seen"]) < quiet_h * 3600:
                continue
            noted = any(e["op"] == "note" and str((e.get("data") or {}).get("text", "")).startswith(RECOVER_TAG)
                        and float(e["at"]) >= float(it["last_seen"]) for e in lg.events(it["id"], limit=50))
            if not noted:
                todo.append(it)
    finally:
        lg.close()
    for it in todo:
        quiet = (now - float(it["last_seen"])) / 3600
        when = dt.datetime.fromtimestamp(float(it["last_seen"]), VN).strftime("%d/%m %H:%M")
        text = (f"{RECOVER_TAG} Không còn vượt ngưỡng từ {when} ({quiet:.0f} giờ, bộ thu khoẻ). Đề xuất đóng: "
                f"`fixed` nếu đã có bản sửa/deploy, `not_a_bug` nếu là dao động tải; gặp lại sẽ tự mở lại.")
        out.append({"id": it["id"], **L.submit(L.new_op("note", "agent:prod_detect", item_id=it["id"], text=text), path)})
    return out


def daily_backup(path: str = "") -> dict:
    try:
        return L.backup(path)
    except (OSError, sqlite3.Error, L.LedgerError) as e:     # a failed backup must not stop detection
        return {"error": str(e)}


def import_outbox_if_writer(path: str = "") -> dict:
    """The detection run is the writer's heartbeat: fold other machines' queued ops in while we are here."""
    try:
        with L.Ledger(path) as lg:
            w = lg.writer()
            if w.get("machine_id") and w["machine_id"] != w["me"]:
                return {"skipped": "not the writer"}
            return L.import_outbox(lg)
    except L.NotWriter:
        return {"skipped": "not the writer"}
