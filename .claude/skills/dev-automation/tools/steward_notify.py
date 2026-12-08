#!/usr/bin/env python3
"""Báo tin của steward qua Telegram (docs/design/repo-steward.md §4.3): S1/S2 mới / tái phát gửi NGAY,
MR mới / cần bạn / agent lỗi gửi ngay, còn lại gom thành tóm tắt mỗi sáng.

Chỉ gửi tới chat của CHÍNH người dùng (bot thông báo: TELEGRAM_NOTIFY_BOT / TELEGRAM_OPS_BOT, chat đầu tiên
trong TELEGRAM_ALLOWED_CHATS[_<BOT>]). Công tắc STEWARD_NOTIFY = telegram (mặc định) | off | file:<đường dẫn>
(ghi ra file thay vì gửi — để thử). Mỗi tin có khoá: cùng khoá không gửi lại trong 30 ngày
(work/steward/notified.json, riêng từng máy).

    python steward_notify.py test                       # gửi 1 tin thử
    python steward_notify.py digest [--send]            # tóm tắt: việc mở S1/S2, cần bạn, MR chờ, quyết định
    python steward_notify.py install-timer [--dry-run] | uninstall-timer   # [WRITE máy] 08:05 mỗi ngày gửi digest
"""

import argparse
import json
import os
import platform
import runpy
import subprocess
import sys
import time
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import paths  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import work as W  # noqa: E402
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)

_RC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "remote-control", "tools")
UNIT = "agentkit-steward-digest"
TTL_S = 30 * 86400


def _mode() -> str:
    v = os.environ.get("STEWARD_NOTIFY")
    if v is None:
        try:
            import config
            v = config.get("STEWARD_NOTIFY")
        except Exception:  # noqa: BLE001
            v = ""
    return (v or "telegram").strip()


def _sent_path() -> str:
    return os.path.join(paths.work_dir(), "steward", "notified.json")


def _load_sent() -> dict:
    try:
        with open(_sent_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sent(d: dict):
    now = time.time()
    d = {k: v for k, v in d.items() if now - float(v) < TTL_S}
    p = _sent_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, p)


def _telegram(text: str) -> tuple:
    sys.path.insert(0, os.path.abspath(_RC))
    import tg_api
    bot = tg_api.notify_bot()
    chats = tg_api.allowed_chats(bot)
    if not chats:
        return False, "TELEGRAM_ALLOWED_CHATS trống"
    r = tg_api.send_message(chats[0], text, bot=bot)
    return bool(r.get("ok")), r.get("description") or ""


def send(text: str, key: str = "") -> dict:
    """Send once per key (30 days). Never raises: a Telegram outage must not break detection or work."""
    mode = _mode()
    if mode == "off":
        return {"sent": False, "why": "STEWARD_NOTIFY=off"}
    sent = _load_sent() if key else {}
    if key and key in sent:
        return {"sent": False, "why": "already sent", "key": key}
    try:
        if mode.startswith("file:"):
            with open(mode[5:], "a", encoding="utf-8") as f:
                f.write(json.dumps({"key": key, "text": text}, ensure_ascii=False) + "\n")
            ok, why = True, ""
        else:
            ok, why = _telegram(text)
    except Exception as e:  # noqa: BLE001
        ok, why = False, f"{type(e).__name__}: {e}"
    if ok and key:
        sent[key] = time.time()
        _save_sent(sent)
    return {"sent": ok, "why": why, "key": key}


def notify_detections(results: list, items: list) -> list:
    """prod_detect --apply: S1/S2 that are NEW or REOPENED -> one message each (a sighting of an open item
    is not news). results = detect.run(), items = detect.apply()."""
    det = {d["fingerprint"]: d for r in results for d in r.get("detections", [])}
    out = []
    for it in items:
        tag = "created" if it.get("created") else ("reopened" if it.get("reopened") else "")
        d = det.get(it.get("fingerprint")) or {}
        if not tag or d.get("severity") not in ("S1", "S2") or not it.get("id"):
            continue
        item = {"id": it["id"], "severity": d["severity"], "project": d.get("project"), "env": "prod",
                "title": d.get("title")}
        # a reopen is news again: the key carries the reopen time bucket (hour)
        key = f"detect:{it['id']}:{tag}" + (f":{int(time.time() // 3600)}" if tag == "reopened" else "")
        out.append({"id": it["id"], **send(W.detection_text(item, tag, d.get("evidence", "")), key)})
    return out


def digest_text(project: str = "") -> str:
    import html
    try:
        lg = L.Ledger(read_only=True)
    except Exception as e:  # noqa: BLE001
        return f"Sổ steward: không mở được ({html.escape(str(e))})"
    try:
        items = lg.list(project=project, status=L.OPEN, limit=500)
        decs = lg.decisions("open")
        closable = []
        for i in items:
            if i.get("source") != "detect":
                continue
            ev = [e for e in lg.events(i["id"], limit=30) if e["op"] in ("note", "add")]
            if ev and ev[-1]["op"] == "note" and str((ev[-1].get("data") or {}).get("text", "")).startswith("[tự hồi]"):
                closable.append(i)
    finally:
        lg.close()
    hot = [i for i in items if i["severity"] in ("S1", "S2")]
    need = [i for i in items if i["status"] in ("needs_human", "blocked")]
    review = [i for i in items if i["status"] == "in_review"]
    lines = [f"☀️ <b>Steward — tóm tắt {time.strftime('%d/%m')}</b>",
             f"Mở {len(items)} · S1/S2 {len(hot)} · cần bạn {len(need)} · MR chờ {len(review)} · có thể đóng "
             f"{len(closable)} · quyết định {len(decs)}"]

    def block(title, rows):
        if rows:
            lines.append(f"\n<b>{title}</b>")
            for i in rows[:8]:
                lines.append(f"• <code>{html.escape(i['id'])}</code> {html.escape(i['severity'])} "
                             f"{html.escape(i['status'])} — {html.escape(i['title'][:90])}")
            if len(rows) > 8:
                lines.append(f"  … +{len(rows) - 8}")
    block("S1/S2", hot)
    block("Cần bạn", need)
    block("MR chờ", review)
    block("Có thể đóng (hết vượt ≥ 6 giờ)", closable)
    for d in decs[:5]:
        lines.append(f"❓ {html.escape(str(d.get('question') or '')[:140])}")
    return "\n".join(lines)


def cmd_install_timer(a):
    root = paths.toolkit_root()
    log = os.path.join(paths.state_path("logs"), "steward_digest.log")
    if platform.system() != "Linux":
        print(json.dumps({"error": True, "message": "chưa cài tự động ngoài Linux — chạy mỗi sáng "
                          "`agentkit.py steward_notify digest --send`"}, ensure_ascii=False))
        return
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    files = {
        os.path.join(unit_dir, f"{UNIT}.service"): f"""[Unit]
Description=Agent-Skill-Toolkit: tóm tắt sổ steward mỗi sáng -> Telegram của bạn

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PYTHONUTF8=1
ExecStart={sys.executable or 'python3'} agentkit.py steward_notify digest --send
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=120
""",
        os.path.join(unit_dir, f"{UNIT}.timer"): """[Unit]
Description=08:05 mỗi ngày: tóm tắt steward

[Timer]
OnCalendar=*-*-* 08:05:00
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
    sub.add_parser("test")
    d = sub.add_parser("digest")
    d.add_argument("--send", action="store_true")
    d.add_argument("--project", default="")
    t = sub.add_parser("install-timer")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")
    a = p.parse_args()
    if a.cmd == "test":
        print(json.dumps(send("🔔 Steward: kênh báo tin Telegram đã nối (tin thử).", key=""), ensure_ascii=False))
    elif a.cmd == "digest":
        text = digest_text(a.project)
        print(text)
        if a.send:
            print(json.dumps(send(text, key=f"digest:{time.strftime('%Y-%m-%d')}:{a.project}"), ensure_ascii=False))
    elif a.cmd == "install-timer":
        cmd_install_timer(a)
    else:
        cmd_uninstall_timer(a)


if __name__ == "__main__":
    main()
