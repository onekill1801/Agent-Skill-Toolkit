#!/usr/bin/env python3
"""Đo CHÍNH toolkit (docs/design/repo-steward.md §14, S1-M) — code cố định, không LLM, chỉ đọc nguồn.

    python toolkit_metrics.py run [--days 7] [--write] [--alert] [--json]   # tính chỉ số tuần; --write lưu
                                                     # work/metrics/toolkit/<YYYY-Www>.json; --alert = luật ngưỡng
                                                     # -> việc `toolkit` trong sổ (gộp theo luật, không nhân bản)
    python toolkit_metrics.py show                    # snapshot gần nhất
    python toolkit_metrics.py install-timer [--dry-run] | uninstall-timer   # [WRITE máy] thứ Hai 08:17 chạy run --write --alert
"""

import argparse
import json
import os
import platform
import runpy
import subprocess
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import paths  # noqa: E402
from agent_skill_toolkit.workflows.steward import metrics as M  # noqa: E402
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)

UNIT = "agentkit-toolkit-metrics"


def _out(x):
    print(json.dumps(x, ensure_ascii=False, indent=2))


def _brief(m: dict, alerts: list) -> str:
    lg, st, dm, fb = m["ledger"], m["store"], m["daemons"], m["feedback"]
    pct = lambda v: "—" if v is None else f"{v:.0%}"  # noqa: E731
    lines = [f"Toolkit {m['window']['label']} ({m['window']['days']:g} ngày)"]
    if lg.get("measured"):
        lines.append(f"  sổ: tạo {lg['items_created']} · đóng {lg['items_closed']} {lg['close_codes']} · "
                     f"verified {lg['verified']} (trung vị {lg['lead_time_h_median']} h) · báo nhầm "
                     f"{pct(lg['false_alarm_rate'])} · mở lại {pct(lg['reopen_rate'])} · tự xong {pct(lg['auto_share'])}")
        lines.append(f"       đang mở {lg['open_items']} · cần bạn {lg['needs_human']} · quyết định chờ "
                     f"{lg['decisions_open']}")
    if st.get("measured"):
        lines.append(f"  agent: {st['agent_runs']} lượt · {st['agent_hours']} h · có token {pct(st['token_measured_share'])}"
                     f" · {st['cost_usd'] if st['cost_usd'] is not None else '—'} USD · task {st['tasks']} "
                     f"(failed {st['tasks_failed']}, blocked {st['blocked_events']})")
    if dm.get("measured"):
        lines.append(f"  daemon: fatal {dm['fatal']} · transient {dm['transient']} · (re)start {dm['restarted']}")
    lines.append(f"  feedback: {fb.get('records', 0)} bản ghi")
    for a in alerts:
        lines.append(f"  ⚠ {a['title']} — {a['evidence']}")
    return "\n".join(lines)


def cmd_run(a):
    m = M.compute(days=a.days)
    alerts = M.check(m, M.previous(m["window"]["label"]))
    m["alerts"] = alerts
    res = {}
    if a.write:
        res["snapshot"] = M.write_snapshot(m)
    if a.alert and alerts:
        res["items"] = M.raise_alerts(alerts, m["window"]["label"])
    if a.json:
        _out({**m, **res})
    else:
        print(_brief(m, alerts))
        for k, v in res.items():
            print(f"  {k}: {json.dumps(v, ensure_ascii=False)}")


def cmd_show(_a):
    _out(M.latest() or {"empty": True, "hint": "toolkit_metrics.py run --write"})


def cmd_install_timer(a):
    root = paths.toolkit_root()
    log = os.path.join(paths.state_path("logs"), "toolkit_metrics.log")
    if platform.system() != "Linux":
        _out({"error": True, "message": f"{platform.system()}: chưa cài tự động — chạy hằng tuần "
                                         "`agentkit.py toolkit_metrics run --write --alert` bằng Task Scheduler/launchd"})
        return
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    files = {
        os.path.join(unit_dir, f"{UNIT}.service"): f"""[Unit]
Description=Agent-Skill-Toolkit: đo chính toolkit (chỉ đọc) + luật ngưỡng -> sổ steward

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PYTHONUTF8=1
ExecStart={sys.executable or 'python3'} agentkit.py toolkit_metrics run --write --alert
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=600
Nice=10
""",
        os.path.join(unit_dir, f"{UNIT}.timer"): """[Unit]
Description=Thứ Hai 08:17: chỉ số tuần của toolkit

[Timer]
OnCalendar=Mon *-*-* 08:17:00
Persistent=true

[Install]
WantedBy=timers.target
"""}
    if a.dry_run:
        _out({"would_write": files})
        return
    os.makedirs(unit_dir, exist_ok=True)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    for p, text in files.items():
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    _out({"installed": list(files), "log": log})


def cmd_uninstall_timer(_a):
    if platform.system() == "Linux":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for ext in ("timer", "service"):
            p = os.path.expanduser(f"~/.config/systemd/user/{UNIT}.{ext}")
            if os.path.isfile(p):
                os.remove(p)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    _out({"uninstalled": UNIT})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--days", type=float, default=7)
    r.add_argument("--write", action="store_true")
    r.add_argument("--alert", action="store_true")
    r.add_argument("--json", action="store_true")
    sub.add_parser("show")
    t = sub.add_parser("install-timer")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")
    a = p.parse_args()
    {"run": cmd_run, "show": cmd_show, "install-timer": cmd_install_timer,
     "uninstall-timer": cmd_uninstall_timer}[a.cmd](a)


if __name__ == "__main__":
    main()
