#!/usr/bin/env python3
"""CHANGELOG chuẩn Keep a Changelog cho mọi repo trong registry — logic ở
agent_skill_toolkit.workflows.changelog (đọc docstring đó để biết cấu hình `changelog` trong projects.json).

    python changelog.py config   [--project P]                       # cấu hình đã tự nhận (nhánh release, họ tag, file ra)
    python changelog.py generate [--project P] [--write] [--authors] [--last N] [--branch B] [--tag-prefix T] [--file F]
    python changelog.py watch    [--project P ...] [--no-fetch] [--force] [--dry-run] [--active-days 60]
    python changelog.py publish  [--project P] [--dry-run]           # [WRITE GitLab] commit CHANGELOG.md + MR vào nhánh release (không merge)
    python changelog.py status                                       # lần sinh gần nhất của từng project
    python changelog.py install-timer [--every 30] [--dry-run]       # [WRITE máy] chạy `watch` định kỳ (systemd user / schtasks)
    python changelog.py uninstall-timer

Thiếu --project: tự nhận project từ thư mục hiện tại (clone hoặc worktree trong registry).
`watch` = bộ tự kích hoạt: chỉ sinh lại khi nhánh release hoặc tag build đổi; project có `changelog.publish`
thì có tag build mới (có thay đổi) -> tự `publish` (nhánh chore/changelog-<ver> + MR, người merge).
Kết quả mặc định: work/changelogs/<project>/CHANGELOG.md (đè bằng changelog.file, vd "repo:CHANGELOG.md").
"""

import argparse
import json
import os
import platform
import runpy
import shutil
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
runpy.run_path(os.path.join(os.path.dirname(os.path.dirname(_HERE)), "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import paths  # noqa: E402
from agent_skill_toolkit.workflows import changelog as cl  # noqa: E402

sys.path.insert(0, _HERE)
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)
import project_config  # noqa: E402

UNIT = "agentkit-changelog"


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _project(args):
    name = project_config.default_project(args)
    if not name:
        raise cl.ChangelogError("thiếu --project (thư mục hiện tại không thuộc project nào trong registry)")
    return name


def _overrides(args):
    return {"release_branch": getattr(args, "branch", None), "tag_prefix": getattr(args, "tag_prefix", None),
            "file": getattr(args, "file", None), "last": getattr(args, "last", None)}


def cmd_config(args):
    cfg = cl.resolve(_project(args), overrides=_overrides(args))
    _out({k: cfg[k] for k in ("project", "repo", "web", "release_branch", "tag_prefix", "targets", "file",
                              "path", "auto", "last", "publish", "detected")})


def cmd_generate(args):
    cfg = cl.resolve(_project(args), overrides=_overrides(args))
    doc, added = cl.generate(cfg, authors=args.authors)
    if not args.write:
        print(doc)
        return
    cl.write(cfg, doc)
    _out({"project": cfg["project"], "file": cfg["path"], "added_versions": added,
          "release_branch": cfg["release_branch"], "tag_prefix": cfg["tag_prefix"]})


def cmd_watch(args):
    report = cl.watch(projects=args.project or None, do_fetch=not args.no_fetch, active_days=args.active_days,
                      force=args.force, dry_run=args.dry_run, log=lambda line: print(line, file=sys.stderr))
    summary = {}
    for row in report:
        key = row["status"].split(":")[0].split(" ")[0]
        summary[key] = summary.get(key, 0) + 1
    _out({"summary": summary,
          "changed": [r for r in report if r["status"] in ("updated", "would-update")],
          "errors": [r for r in report if r["status"].startswith("error")]})


def cmd_publish(args):
    cfg = cl.resolve(_project(args), overrides=_overrides(args))
    if not cfg.get("publish"):
        cfg["publish"] = cl.resolve(cfg["project"], overrides={"publish": {"mode": "mr"}})["publish"]
    res = cl.publish(cfg, dry_run=args.dry_run, authors=args.authors)
    preview = res.pop("preview", None)
    if preview and args.show:
        print(preview, file=sys.stderr)
    _out(res)


def cmd_status(_args):
    _out(cl._load_state())


def _python():
    return sys.executable or shutil.which("python3") or "python3"


def cmd_install_timer(args):
    root = paths.toolkit_root()
    every = max(5, min(60, int(args.every)))
    every_cal = "00" if every == 60 else f"03/{every}"  # phút 03, 03+every, ... (lệch phút 0 cho đỡ dồn)
    log = os.path.join(paths.state_path("logs"), "changelog_watch.log")
    system = platform.system()
    if system == "Linux":
        unit_dir = os.path.expanduser("~/.config/systemd/user")
        service = f"""[Unit]
Description=Agent-Skill-Toolkit: sinh CHANGELOG khi nhánh release / tag build đổi (chỉ đọc git)

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PATH={os.path.expanduser('~/.local/bin')}:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUTF8=1
ExecStart={_python()} agentkit.py changelog watch
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=1800
Nice=10
"""
        timer = f"""[Unit]
Description=Mỗi {every} phút: kiểm nhánh release/tag build các repo, sinh lại CHANGELOG nếu đổi

[Timer]
OnCalendar=*-*-* *:{every_cal}:00
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
"""
        files = {os.path.join(unit_dir, f"{UNIT}.service"): service, os.path.join(unit_dir, f"{UNIT}.timer"): timer}
        if args.dry_run:
            _out({"would_write": files, "then": f"systemctl --user daemon-reload && systemctl --user enable --now {UNIT}.timer"})
            return
        os.makedirs(unit_dir, exist_ok=True)
        os.makedirs(os.path.dirname(log), exist_ok=True)
        for path, text in files.items():
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
        subprocess.run(["systemctl", "--user", "restart", f"{UNIT}.timer"], check=True)  # nạp lịch mới
        _out({"installed": list(files), "every_min": every, "log": log,
              "next": subprocess.run(["systemctl", "--user", "list-timers", f"{UNIT}.timer", "--no-pager"],
                                     capture_output=True, text=True).stdout.strip()})
    elif system == "Windows":
        cmd = ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(every), "/TN", UNIT,
               "/TR", f'cmd /c cd /d "{root}" && "{_python()}" agentkit.py changelog watch >> "{log}" 2>&1']
        if args.dry_run:
            _out({"would_run": cmd})
            return
        os.makedirs(os.path.dirname(log), exist_ok=True)
        subprocess.run(cmd, check=True)
        _out({"installed": UNIT, "every_min": every, "log": log})
    else:
        _out({"error": True, "message": f"{system}: chưa hỗ trợ cài tự động — chạy `agentkit.py changelog watch` "
                                         f"mỗi {every} phút bằng launchd/cron"})


def cmd_uninstall_timer(_args):
    if platform.system() == "Linux":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for ext in ("timer", "service"):
            path = os.path.expanduser(f"~/.config/systemd/user/{UNIT}.{ext}")
            if os.path.isfile(path):
                os.remove(path)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    elif platform.system() == "Windows":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", UNIT], check=False)
    _out({"uninstalled": UNIT})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--project")
        sp.add_argument("--branch", help="nhánh release (đè cấu hình)")
        sp.add_argument("--tag-prefix", help='họ tag build, vd "prod-econ." ("" = theo ngày)')
        sp.add_argument("--file", help='file ra: "work:changelogs/x/CHANGELOG.md" | "repo:CHANGELOG.md" | đường dẫn')
        sp.add_argument("--last", type=int, help="số phiên bản gần nhất xét")

    common(sub.add_parser("config"))
    g = sub.add_parser("generate")
    common(g)
    g.add_argument("--write", action="store_true")
    g.add_argument("--authors", action="store_true")
    w = sub.add_parser("watch")
    w.add_argument("--project", action="append", help="chỉ các project này (lặp lại được)")
    w.add_argument("--no-fetch", action="store_true")
    w.add_argument("--force", action="store_true", help="sinh lại kể cả khi không đổi")
    w.add_argument("--dry-run", action="store_true")
    w.add_argument("--active-days", type=int, default=60)
    pb = sub.add_parser("publish")
    common(pb)
    pb.add_argument("--dry-run", action="store_true")
    pb.add_argument("--show", action="store_true", help="in nội dung sẽ commit (stderr) khi --dry-run")
    pb.add_argument("--authors", action="store_true")
    sub.add_parser("status")
    t = sub.add_parser("install-timer")
    t.add_argument("--every", type=int, default=30, help="phút giữa hai lượt (mặc định 30)")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")

    args = p.parse_args()
    handler = {"config": cmd_config, "generate": cmd_generate, "watch": cmd_watch, "publish": cmd_publish, "status": cmd_status,
               "install-timer": cmd_install_timer, "uninstall-timer": cmd_uninstall_timer}[args.cmd]
    try:
        handler(args)
    except cl.ChangelogError as e:
        _out({"error": True, "message": str(e)})
        sys.exit(1)


if __name__ == "__main__":
    main()
