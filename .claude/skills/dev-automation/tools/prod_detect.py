#!/usr/bin/env python3
"""Nhóm ④ — PHÁT HIỆN (docs/design/repo-steward.md §5, S1): luật cố định trên số đo prod mỗi giờ.

Chỉ đọc work/metrics/<service>/*.jsonl (prod_snapshot.py ghi), không gọi mạng, không LLM.
So giờ mới nhất với NỀN = cùng giờ các ngày trước (cùng loại ngày thường / cuối tuần).

    python prod_detect.py run [--service S ...] [--apply] [--json]   # --apply: mỗi phát hiện -> việc trong sổ
                                                                      # (fingerprint cố định: gặp lại = gộp/mở lại)
                                                                      # S1/S2 mới/tái phát -> Telegram (steward_notify)
    python prod_detect.py install-timer [--dry-run] | uninstall-timer # [WRITE máy] mỗi giờ phút :25 chạy run --apply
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
from agent_skill_toolkit.workflows.steward import detect as D  # noqa: E402
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)

UNIT = "agentkit-prod-detect"


def cmd_run(a):
    res = D.run(only=a.service or None)
    out = {"results": res}
    if a.apply:
        out["outbox"] = D.import_outbox_if_writer()
        out["backup"] = D.daily_backup()
        out["items"] = D.apply(res)
        out["roots"] = D.propose_roots(out["items"])   # new items near another one of the same service -> same_root?
        out["recovered"] = D.recovered(res)    # stopped firing >= 6 h on a healthy collector -> note "đề xuất đóng"
        import steward_notify               # S1/S2 new or reopened -> Telegram now (STEWARD_NOTIFY=off to mute)
        out["notified"] = steward_notify.notify_detections(res, out["items"])
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    for r in res:
        print(f"== {r['service']} (giờ cuối {r.get('last_hour', '—')})" + (f" · {'; '.join(r['notes'])}" if r["notes"] else ""))
        for d in r["detections"]:
            print(f"  {d['severity']} [{d['rule']}] {d['title']} — {d['evidence']}")
        if not r["detections"]:
            print("  không có gì vượt ngưỡng")
    if out.get("backup"):
        print(f"  sổ: backup {json.dumps(out['backup'], ensure_ascii=False)} · outbox {json.dumps(out['outbox'], ensure_ascii=False)}")
    for it in out.get("items", []):
        tag = "mới" if it.get("created") else ("MỞ LẠI" if it.get("reopened") else "gặp lại")
        print(f"  → sổ {it.get('id', '(outbox)')} ({tag}) {it['fingerprint']}")
    for r in out.get("recovered", []):
        print(f"  ✓ tự hồi {r['id']} — đã ghi đề xuất đóng")
    for n in out.get("notified", []):
        print(f"  📨 {n['id']}: {'đã gửi' if n.get('sent') else 'không gửi — ' + str(n.get('why'))}")


def cmd_install_timer(a):
    root = paths.toolkit_root()
    log = os.path.join(paths.state_path("logs"), "prod_detect.log")
    if platform.system() != "Linux":
        print(json.dumps({"error": True, "message": "chưa cài tự động ngoài Linux — chạy mỗi giờ "
                          "`agentkit.py prod_detect run --apply` bằng Task Scheduler"}, ensure_ascii=False))
        return
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    files = {
        os.path.join(unit_dir, f"{UNIT}.service"): f"""[Unit]
Description=Agent-Skill-Toolkit: phát hiện vấn đề prod từ số đo mỗi giờ (chỉ đọc) -> sổ steward

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PYTHONUTF8=1
ExecStart={sys.executable or 'python3'} agentkit.py prod_detect run --apply
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=300
Nice=10
""",
        os.path.join(unit_dir, f"{UNIT}.timer"): """[Unit]
Description=Mỗi giờ phút :25 (sau prod_snapshot :07 và etask-stats :12)

[Timer]
OnCalendar=*-*-* *:25:00
Persistent=true

[Install]
WantedBy=timers.target
"""}
    if a.dry_run:
        print(json.dumps({"would_write": files}, ensure_ascii=False, indent=2))
        return
    os.makedirs(unit_dir, exist_ok=True)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    for p, text in files.items():
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    print(json.dumps({"installed": list(files), "log": log}, ensure_ascii=False))


def cmd_uninstall_timer(_a):
    if platform.system() == "Linux":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for ext in ("timer", "service"):
            p = os.path.expanduser(f"~/.config/systemd/user/{UNIT}.{ext}")
            if os.path.isfile(p):
                os.remove(p)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(json.dumps({"uninstalled": UNIT}))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--service", action="append")
    r.add_argument("--apply", action="store_true")
    r.add_argument("--json", action="store_true")
    t = sub.add_parser("install-timer")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")
    a = p.parse_args()
    {"run": cmd_run, "install-timer": cmd_install_timer, "uninstall-timer": cmd_uninstall_timer}[a.cmd](a)


if __name__ == "__main__":
    main()
